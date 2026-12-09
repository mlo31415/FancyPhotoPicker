"""
FancyPhotoPicker.py  (FPP)

Copies a photo from the fanac.org photo site (Piwigo, photos.fanac.org) to Fancyclopedia 3
(MediaWiki, fancyclopedia.org) and puts the wikitext to show it on the clipboard.

The main window is a browser on the photo site, opening wherever it was last left.  Dig down
to a photo and right-click either its thumbnail in an album or anywhere on the photo's own
page, and choose Select Photo.  (Piwigo names every photo by a number in its links --
picture.php?/1234 -- and that number is how the photo is found.)

The photo is fetched as an anonymous visitor would, unless there is a "Piwigo Credentials.json"
beside FPP -- the same file the other Piwigo tools use -- in which case FPP logs in with it
first, and photos only members can see can be copied too.  (Being logged in in FPP's own
browser does not count: that login stays in the browser.)

A dialog then shows the photo with three boxes to edit, filled in from the photo site:

    File name   the name of the file on Fancy, made from the caption
    Caption     the photo's description (or its title, when it has no description)
    Credits     the photo's author, less any "Photo by"

Copy to Fancy logs in to Fancy with the bot password in "FancyPhotoPicker Credentials.json"
(see ReadCredentials), uploads the photo under that name with a file page holding the
caption and "Thanks to <credits>.", and puts on the clipboard the wikitext for a thumbnail
on the right of a page, captioned the way Fancy's other photos are:

    [[File:Name.jpg|thumb|right|'''Caption'''<br>''Thanks to Credits.'']]

If the very same photo is already on Fancy (MediaWiki keeps a checksum of every file), the
user is offered that file instead of a second copy of it.  A file name already in use on
Fancy is refused, and the dialog stays open to have it changed.
"""
from __future__ import annotations

import hashlib
import html
import io
import json
import os
import re
import sys

import requests
import wx
import wx.html2

SettingsFileName="FancyPhotoPicker Settings.json"
CredentialsFileName="FancyPhotoPicker Credentials.json"
PiwigoCredentialsFileName="Piwigo Credentials.json"

DefaultURL="https://photos.fanac.org/"
PiwigoAPI="https://photos.fanac.org/ws.php"
DefaultFancyAPI="https://fancyclopedia.org/api.php"

# Both sites are asked who is calling.  A plain name for the program, nothing about the user.
UserAgent="FancyPhotoPicker/1.0 (python-requests)"

# What Fancy will take (its siteinfo, less PDF), and characters MediaWiki will not have in a
# file name.  ':', '/' and '\' are legal in page titles but not in file names.
AllowedExtensions={".jpg", ".jpeg", ".png", ".gif", ".webp"}
IllegalFileNameCharacters='#<>[]|{}:/\\'

# How long the file name made from a caption may be, less its extension.  A caption can run to
# hundreds of characters; a name that long is a nuisance on every page which uses it.
MaxDefaultNameLength=100

# The largest the photo is shown in the dialog, in 96-to-the-inch units.
PreviewWidth=700
PreviewHeight=500

# A Piwigo photo's number, as it appears in a link to its page: picture.php?/1234/category/56
PhotoIdPattern=re.compile(r"picture\.php\?/(\d+)")

# Run in every page the browser loads.  It takes over the right-click menu and tells FPP what
# was under the mouse: the link it was in (a thumbnail in an album is a link to the photo's
# page), and the page itself.
ContextMenuScript="""
document.addEventListener('contextmenu', function(e) {
    e.preventDefault();
    var a=(e.target && e.target.closest) ? e.target.closest('a[href]') : null;
    window.fpp.postMessage(JSON.stringify({link: a ? a.href : '', page: location.href}));
}, true);
"""


# Where the program's own directory is.  PyInstaller unpacks a frozen program into a
# temporary folder and points __file__ at that, so the settings and credentials must be
# looked for beside the executable instead.
def ProgramDirectory() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


# The settings: the last page the browser showed, and where the windows were.  A missing or
# unreadable file just means starting afresh.
def ReadSettings() -> dict:
    try:
        with open(os.path.join(ProgramDirectory(), SettingsFileName), "r", encoding="utf-8") as f:
            settings=json.load(f)
        if isinstance(settings, dict):
            return settings
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def WriteSettings(settings: dict) -> None:
    try:
        with open(os.path.join(ProgramDirectory(), SettingsFileName), "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except OSError:
        pass        # Losing the last URL is no reason to stop anyone working


# A window's place, moved (and if need be shrunk) to lie wholly on a screen.  A window whose
# middle is on a screen stays on that one; one whose middle is on none -- the monitor it was
# on has gone, or the screens have been rearranged -- goes to the screen nearest to it.
def OnScreen(rect: wx.Rect) -> wx.Rect:
    cx, cy=rect.x+rect.width//2, rect.y+rect.height//2

    def Distance(area: wx.Rect) -> int:     # From the window's middle to the screen; 0 if on it
        dx=max(area.x-cx, 0, cx-(area.x+area.width-1))
        dy=max(area.y-cy, 0, cy-(area.y+area.height-1))
        return dx*dx+dy*dy

    area=min((wx.Display(i).GetClientArea() for i in range(wx.Display.GetCount())), key=Distance)
    width=min(rect.width, area.width)
    height=min(rect.height, area.height)
    x=min(max(rect.x, area.x), area.x+area.width-width)
    y=min(max(rect.y, area.y), area.y+area.height-height)
    return wx.Rect(x, y, width, height)


# Remember where a window is, under its own name in the settings.  A minimised window's place
# is not worth keeping, and a maximised one's is the screen's: the place it had before is kept.
def SaveWindowPlace(settings: dict, key: str, window: wx.TopLevelWindow) -> None:
    if window.IsIconized() or window.IsMaximized():
        return
    r=window.GetRect()
    settings[key]=[r.x, r.y, r.width, r.height]


# The place a window was saved with, or None if it has not been saved yet.
def SavedWindowPlace(settings: dict, key: str) -> wx.Rect|None:
    try:
        return wx.Rect(*[int(v) for v in settings[key]])
    except (KeyError, TypeError, ValueError):
        return None


class FPPError(Exception):
    """Something the user is to be told about, in words they can act on."""


# The Fancy login.  The file is secret (it is in .gitignore) and looks like this:
#
#   {
#     "username": "YourName@FancyPhotoPicker",
#     "password": "the bot password Special:BotPasswords made",
#     "api": "https://fancyclopedia.org/api.php"
#   }
#
# "api" may be left out.  The username is the wiki account's name, '@', and the bot's name.
def ReadCredentials() -> dict:
    path=os.path.join(ProgramDirectory(), CredentialsFileName)
    example=('{\n  "username": "YourName@FancyPhotoPicker",\n'
             '  "password": "the bot password from Special:BotPasswords"\n}')
    try:
        with open(path, "r", encoding="utf-8") as f:
            creds=json.load(f)
    except OSError:
        raise FPPError(f"There is no credentials file.  Please create\n\n    {path}\n\nholding\n\n{example}")
    except json.JSONDecodeError as e:
        raise FPPError(f"'{CredentialsFileName}' cannot be read: {e}")
    if not isinstance(creds, dict) or not creds.get("username") or not creds.get("password"):
        raise FPPError(f"'{CredentialsFileName}' needs a username and a password, like this:\n\n{example}")
    return creds


# Piwigo text fields hold HTML; the boxes want plain text on one line.
def HtmlToText(s: str|None) -> str:
    if not s:
        return ""
    s=re.sub(r"<[^>]*>", " ", s)
    s=html.unescape(s)
    return " ".join(s.split())


# Piwigo's author field is often written out in full ("Photo by Bob Tucker"), while the credit
# wants only the name, since "Thanks to" goes in front of it.
def CreditFromAuthor(author: str|None) -> str:
    credit=HtmlToText(author)
    credit=re.sub(r"^(photo(graph)?s?\s+by|photo(graph)?s?\s*:|courtesy\s+of|by)\s+", "", credit, flags=re.IGNORECASE)
    return credit.strip()


# A file name made from the caption: shortened at a word if it is long, the characters
# MediaWiki will not take replaced, and the photo's own extension on the end.
def FileNameFromCaption(caption: str, ext: str) -> str:
    name=caption
    for c in IllegalFileNameCharacters:
        name=name.replace(c, "-")
    name=" ".join(name.split())
    if len(name) > MaxDefaultNameLength:
        name=name[:MaxDefaultNameLength].rsplit(" ", 1)[0]
    name=name.rstrip(" .,;-")
    if name == "":
        name="Photo"
    return name+ext


# Check the file name the user ended up with, and return it tidied up: the photo's own
# extension added if they took it off, and spaces run together.
def CheckFileName(name: str, ext: str) -> str:
    name=" ".join(name.split())
    if name == "":
        raise FPPError("The file name is empty.")
    bad=sorted({c for c in name if c in IllegalFileNameCharacters})
    if bad:
        raise FPPError(f"A file name on Fancy may not contain {' '.join(bad)}")
    if os.path.splitext(name)[1].lower() not in AllowedExtensions:
        name+=ext
    if len(name.encode("utf-8")) > 240:
        raise FPPError("The file name is too long for Fancy; please shorten it.")
    return name


# "Thanks to Bob Tucker." -- with the full stop only if the credit doesn't end in one already.
def ThanksLine(credit: str) -> str:
    if credit == "":
        return ""
    if credit[-1] not in ".!?":
        credit+="."
    return f"Thanks to {credit}"


# The wikitext for a thumbnail on the right, captioned the way Fancy's other photos are.  A '|'
# in the caption would end it early, so it is written as {{!}}.
def ThumbnailWikitext(fileName: str, caption: str, credit: str) -> str:
    text=f"'''{caption}'''" if caption else ""
    thanks=ThanksLine(credit)
    if thanks:
        text+=(f"<br>''{thanks}''" if text else f"''{thanks}''")
    text=text.replace("|", "{{!}}")
    return f"[[File:{fileName}|thumb|right|{text}]]"


# A session with the photo site, and the address of its API.  If "Piwigo Credentials.json" is
# beside FPP it is logged in with that -- the file the other Piwigo tools use, in the same form:
#
#   {"url": "https://photos.fanac.org", "username": "...", "password": "...", "verify_ssl": true}
#
# -- and if not it is anonymous.  A file which is there but will not log in is reported rather
# than quietly passed over: whoever put it there expects to see what that account can.
def PiwigoSession() -> tuple[requests.Session, str, bool]:
    session=requests.Session()
    session.headers["User-Agent"]=UserAgent
    path=os.path.join(ProgramDirectory(), PiwigoCredentialsFileName)
    if not os.path.exists(path):
        return session, PiwigoAPI, False

    try:
        with open(path, "r", encoding="utf-8") as f:
            creds=json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise FPPError(f"'{PiwigoCredentialsFileName}' cannot be read: {e}")
    if not isinstance(creds, dict) or not creds.get("username") or not creds.get("password"):
        raise FPPError(f"'{PiwigoCredentialsFileName}' needs a username and a password.")
    api=creds["url"].strip().rstrip("/")+"/ws.php" if creds.get("url") else PiwigoAPI
    session.verify=creds.get("verify_ssl", True)

    try:
        reply=session.post(api, params={"format": "json"}, timeout=30,
                           data={"method": "pwg.session.login", "username": creds["username"], "password": creds["password"]}).json()
        if reply.get("stat") == "ok":
            reply=session.get(api, params={"format": "json", "method": "pwg.session.getStatus"}, timeout=30).json()
    except (requests.RequestException, ValueError) as e:
        raise FPPError(f"The photo site could not be reached to log in:\n\n{e}")
    if reply.get("stat") != "ok" or reply.get("result", {}).get("username") in (None, "guest"):
        raise FPPError(f"The photo site refused the login in '{PiwigoCredentialsFileName}' "
                       f"({reply.get('message', 'no reason given')}).\n\nTake the file away to fetch photos anonymously.")
    return session, api, True


# One photo off the photo site, with what is known about it.
class Photo:
    def __init__(self, photoId: int):
        self.Id=photoId
        session, api, loggedIn=PiwigoSession()
        try:
            r=session.get(api, params={"format": "json", "method": "pwg.images.getInfo", "image_id": photoId}, timeout=30)
            reply=r.json()      # Not raise_for_status(): a photo Piwigo won't give out comes back as a 404 with its reason in the JSON
        except (requests.RequestException, ValueError) as e:
            raise FPPError(f"The photo site could not be asked about photo {photoId}:\n\n{e}")
        if reply.get("stat") != "ok":
            if loggedIn:
                why=f"The account in '{PiwigoCredentialsFileName}' cannot see it."
            else:
                why=f"Only photos which anyone can see can be copied, unless a '{PiwigoCredentialsFileName}' is put beside FPP."
            raise FPPError(f"The photo site would not give out photo {photoId} ({reply.get('message', 'no reason given')}).\n\n{why}")
        info=reply["result"]

        self.PageURL=info.get("page_url") or f"https://photos.fanac.org/picture.php?/{photoId}"
        self.ImageURL=info.get("element_url") or ""
        if self.ImageURL == "":
            raise FPPError(f"The photo site gave no picture for photo {photoId}.")
        self.Ext=os.path.splitext(self.ImageURL.split("?")[0])[1].lower() or ".jpg"
        if self.Ext not in AllowedExtensions:
            raise FPPError(f"Photo {photoId} is a {self.Ext} file, which Fancy does not take.")

        self.Caption=HtmlToText(info.get("comment")) or HtmlToText(info.get("name"))
        self.Credit=CreditFromAuthor(info.get("author"))

        try:
            r=session.get(self.ImageURL, timeout=120)
            r.raise_for_status()
        except requests.RequestException as e:
            raise FPPError(f"Photo {photoId} could not be downloaded:\n\n{e}")
        self.Data=r.content


# A logged-in session with Fancy's API.
class Fancy:
    def __init__(self):
        creds=ReadCredentials()
        self.API=creds.get("api") or DefaultFancyAPI
        self.Session=requests.Session()
        self.Session.headers["User-Agent"]=UserAgent

        token=self.Get(action="query", meta="tokens", type="login")["query"]["tokens"]["logintoken"]
        reply=self.Post(action="login", lgname=creds["username"], lgpassword=creds["password"], lgtoken=token)
        if reply.get("login", {}).get("result") != "Success":
            raise FPPError(f"Fancy refused the login for {creds['username']}:\n\n"
                           f"{reply.get('login', {}).get('reason', reply)}\n\n"
                           f"The username in '{CredentialsFileName}' is the account name, '@', and the bot's name.")
        self.CheckRights(creds["username"])

    # A bot password has only the rights its grants give it, and an upload needs three: the
    # upload itself, and creating and editing the file's own page.  Without them Fancy just
    # says the action is "limited to users in the group: Users", which helps nobody.
    NeededRights={"upload": "Upload new files", "edit": "Edit existing pages", "createpage": "Create, edit, and move pages"}

    def CheckRights(self, username: str) -> None:
        user=self.Get(action="query", meta="userinfo", uiprop="rights")["query"]["userinfo"]
        if "anon" in user:
            raise FPPError(f"Fancy accepted the login for {username}, but then did not recognise it.")
        missing=[grant for right, grant in self.NeededRights.items() if right not in user.get("rights", [])]
        if missing:
            raise FPPError(f"Logged in to Fancy as {user.get('name', username)}, but the bot password may not upload.\n\n"
                           f"On Fancy, go to Special:BotPasswords, choose the bot, and tick:\n\n"+
                           "\n".join(f"    {g}" for g in missing)+
                           "\n\nIf they are ticked already, the account itself is not allowed to upload.")

    def Get(self, **params) -> dict:
        return self.Call("get", params)

    def Post(self, files=None, **params) -> dict:
        return self.Call("post", params, files)

    def Call(self, method: str, params: dict, files=None) -> dict:
        params["format"]="json"
        try:
            if method == "get":
                r=self.Session.get(self.API, params=params, timeout=60)
            else:
                r=self.Session.post(self.API, data=params, files=files, timeout=300)
            r.raise_for_status()
            reply=r.json()
        except (requests.RequestException, ValueError) as e:
            raise FPPError(f"Fancy could not be reached:\n\n{e}")
        if "error" in reply:
            raise FPPError(f"Fancy said: {reply['error'].get('info', reply['error'])}")
        return reply

    # The name of a file on Fancy which is this very photo, if there is one.
    def FindDuplicate(self, data: bytes) -> str|None:
        sha1=hashlib.sha1(data).hexdigest()
        found=self.Get(action="query", list="allimages", aisha1=sha1, ailimit=1)["query"]["allimages"]
        return found[0]["name"].replace("_", " ") if found else None

    def FileExists(self, fileName: str) -> bool:
        pages=self.Get(action="query", titles=f"File:{fileName}")["query"]["pages"]
        return not all("missing" in p for p in pages.values())

    # Upload the photo and return the name Fancy filed it under (MediaWiki capitalises the
    # first letter, so it may not be quite the name asked for).
    def Upload(self, fileName: str, data: bytes, pageText: str, comment: str) -> str:
        token=self.Get(action="query", meta="tokens")["query"]["tokens"]["csrftoken"]
        reply=self.Post(action="upload", filename=fileName, text=pageText, comment=comment, token=token,
                        files={"file": (fileName, data)})
        upload=reply.get("upload", {})
        if upload.get("result") == "Success":
            return upload["filename"].replace("_", " ")
        if upload.get("result") == "Warning":
            warnings="\n".join(f"    {k}: {v}" for k, v in upload.get("warnings", {}).items())
            raise FPPError(f"Fancy did not take the photo, warning that\n\n{warnings}")
        raise FPPError(f"Fancy did not take the photo:\n\n{reply}")


# Put text on the clipboard, and leave it there when FPP closes.
def CopyToClipboard(text: str) -> bool:
    if not wx.TheClipboard.Open():
        return False
    try:
        wx.TheClipboard.SetData(wx.TextDataObject(text))
        wx.TheClipboard.Flush()
    finally:
        wx.TheClipboard.Close()
    return True


# The photo, with its file name, caption and credits to edit, and Copy to Fancy and Cancel.
# On a successful copy the dialog ends with wx.ID_OK and Wikitext holds what went on the
# clipboard.
class PhotoDialog(wx.Dialog):
    def __init__(self, parent: wx.Window, photo: Photo, settings: dict):
        super().__init__(parent, title=f"Photo {photo.Id}", style=wx.DEFAULT_DIALOG_STYLE|wx.RESIZE_BORDER)
        self.Photo=photo
        self.Wikitext=""

        sizer=wx.BoxSizer(wx.VERTICAL)

        image=wx.Image(io.BytesIO(photo.Data))
        if image.IsOk():
            maxW, maxH=self.FromDIP(PreviewWidth), self.FromDIP(PreviewHeight)
            scale=min(maxW/image.GetWidth(), maxH/image.GetHeight(), 1.0)
            if scale < 1.0:
                image=image.Scale(max(1, int(image.GetWidth()*scale)), max(1, int(image.GetHeight()*scale)), wx.IMAGE_QUALITY_HIGH)
            sizer.Add(wx.StaticBitmap(self, bitmap=wx.Bitmap(image)), 0, wx.ALL|wx.ALIGN_CENTER, 10)
        else:
            sizer.Add(wx.StaticText(self, label="(The photo cannot be shown here, but can still be copied.)"), 0, wx.ALL, 10)

        grid=wx.FlexGridSizer(cols=2, vgap=6, hgap=8)
        grid.AddGrowableCol(1)
        self.FileNameBox=wx.TextCtrl(self, value=FileNameFromCaption(photo.Caption, photo.Ext))
        self.CaptionBox=wx.TextCtrl(self, value=photo.Caption, style=wx.TE_MULTILINE, size=self.FromDIP(wx.Size(600, 70)))     # Wide enough to edit in, under even a small photo
        self.CreditsBox=wx.TextCtrl(self, value=photo.Credit)
        for label, box in (("File name:", self.FileNameBox), ("Caption:", self.CaptionBox), ("Credits:", self.CreditsBox)):
            grid.Add(wx.StaticText(self, label=label), 0, wx.ALIGN_TOP|wx.TOP, 3)
            grid.Add(box, 1, wx.EXPAND)
        sizer.Add(grid, 1, wx.EXPAND|wx.LEFT|wx.RIGHT, 10)

        buttons=wx.BoxSizer(wx.HORIZONTAL)
        copyButton=wx.Button(self, label="Copy to Fancy")
        copyButton.SetDefault()
        buttons.Add(copyButton, 0, wx.RIGHT, 8)
        buttons.Add(wx.Button(self, wx.ID_CANCEL, label="Cancel"))
        sizer.Add(buttons, 0, wx.ALL|wx.ALIGN_RIGHT, 10)

        copyButton.Bind(wx.EVT_BUTTON, self.OnCopyToFancy)
        self.SetSizerAndFit(sizer)
        self.SetMinSize(self.GetSize())

        # Where it was last time, but never smaller than this photo needs: photos differ in
        # size, and a dialog sized for a small one would cut a big one off.
        saved=SavedWindowPlace(settings, "PhotoDialog")
        if saved is not None:
            fitted=self.GetSize()
            self.SetRect(OnScreen(wx.Rect(saved.x, saved.y, max(saved.width, fitted.width), max(saved.height, fitted.height))))
        else:
            self.CentreOnParent()
            self.SetRect(OnScreen(self.GetRect()))

    def OnCopyToFancy(self, event: wx.CommandEvent) -> None:
        caption=" ".join(self.CaptionBox.GetValue().split())
        credit=" ".join(self.CreditsBox.GetValue().split())
        try:
            fileName=CheckFileName(self.FileNameBox.GetValue(), self.Photo.Ext)
            with wx.BusyCursor():
                fancy=Fancy()
                existing=fancy.FindDuplicate(self.Photo.Data)
            if existing is not None:
                if wx.MessageBox(f"This photo is already on Fancy, as\n\n    File:{existing}\n\nUse that file instead of uploading it again?",
                                 "FancyPhotoPicker", wx.YES_NO|wx.ICON_QUESTION, self) != wx.YES:
                    return
                fileName=existing
            else:
                with wx.BusyCursor():
                    if fancy.FileExists(fileName):
                        raise FPPError(f"Fancy already has a different file named\n\n    File:{fileName}\n\nPlease choose another name.")
                    pageText=caption
                    thanks=ThanksLine(credit)
                    if thanks:
                        pageText+=("\n\n" if pageText else "")+thanks
                    fileName=fancy.Upload(fileName, self.Photo.Data, pageText, f"Uploaded by FancyPhotoPicker from {self.Photo.PageURL}")
        except FPPError as e:
            wx.MessageBox(str(e), "FancyPhotoPicker", wx.OK|wx.ICON_ERROR, self)
            return

        self.Wikitext=ThumbnailWikitext(fileName, caption, credit)
        if not CopyToClipboard(self.Wikitext):
            wx.MessageBox(f"The photo is on Fancy, but the clipboard could not be opened.  The wikitext is\n\n{self.Wikitext}",
                          "FancyPhotoPicker", wx.OK|wx.ICON_WARNING, self)
        self.EndModal(wx.ID_OK)


class MainFrame(wx.Frame):
    def __init__(self):
        super().__init__(None, title="FancyPhotoPicker")
        self.Settings=ReadSettings()

        panel=wx.Panel(self)
        bar=wx.BoxSizer(wx.HORIZONTAL)
        for label, handler in (("<", self.OnBack), (">", self.OnForward), ("Home", self.OnHome)):
            button=wx.Button(panel, label=label, style=wx.BU_EXACTFIT)
            button.Bind(wx.EVT_BUTTON, handler)
            bar.Add(button, 0, wx.RIGHT, 4)
        self.URLBox=wx.TextCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.URLBox.Bind(wx.EVT_TEXT_ENTER, self.OnURLEntered)
        bar.Add(self.URLBox, 1, wx.ALIGN_CENTER_VERTICAL)

        self.Browser=wx.html2.WebView.New(panel)
        if not self.Browser.AddScriptMessageHandler("fpp"):
            wx.MessageBox("The browser will not pass on right-clicks, so photos cannot be selected.",
                          "FancyPhotoPicker", wx.OK|wx.ICON_ERROR)
        self.Browser.AddUserScript(ContextMenuScript)
        self.Browser.Bind(wx.html2.EVT_WEBVIEW_SCRIPT_MESSAGE_RECEIVED, self.OnRightClick)
        self.Browser.Bind(wx.html2.EVT_WEBVIEW_LOADED, self.OnLoaded)
        self.Browser.Bind(wx.html2.EVT_WEBVIEW_NEWWINDOW, lambda e: self.Browser.LoadURL(e.GetURL()))

        sizer=wx.BoxSizer(wx.VERTICAL)
        sizer.Add(bar, 0, wx.EXPAND|wx.ALL, 4)
        sizer.Add(self.Browser, 1, wx.EXPAND)
        panel.SetSizer(sizer)
        self.CreateStatusBar()
        self.SetStatusText("Right-click a photo, or anywhere on a photo's own page, to select it.")

        saved=SavedWindowPlace(self.Settings, "MainWindow")
        if saved is not None:
            self.SetRect(OnScreen(saved))
        else:
            self.SetSize(self.FromDIP(wx.Size(1200, 900)))
            self.Centre()
        if self.Settings.get("MainWindowMaximized"):
            self.Maximize()
        self.Bind(wx.EVT_CLOSE, self.OnClose)

        self.Browser.LoadURL(self.Settings.get("LastURL") or DefaultURL)

    def OnBack(self, event) -> None:
        if self.Browser.CanGoBack():
            self.Browser.GoBack()

    def OnForward(self, event) -> None:
        if self.Browser.CanGoForward():
            self.Browser.GoForward()

    def OnHome(self, event) -> None:
        self.Browser.LoadURL(DefaultURL)

    def OnURLEntered(self, event) -> None:
        url=self.URLBox.GetValue().strip()
        if url:
            if "://" not in url:
                url="https://"+url
            self.Browser.LoadURL(url)

    def OnLoaded(self, event: wx.html2.WebViewEvent) -> None:
        url=self.Browser.GetCurrentURL()
        self.URLBox.ChangeValue(url)
        if url.startswith("http"):
            self.Settings["LastURL"]=url
            WriteSettings(self.Settings)

    # The page's script took over the right-click and has said what was under the mouse.
    def OnRightClick(self, event: wx.html2.WebViewEvent) -> None:
        try:
            where=json.loads(event.GetString())
        except json.JSONDecodeError:
            return
        # On a photo's own page it is always that photo: the page also has links to its
        # neighbours (thumbnails, Previous, Next), and a right-click on one of those is not
        # meant to pick it.  Elsewhere it is the thumbnail under the mouse.
        m=PhotoIdPattern.search(where.get("page", "")) or PhotoIdPattern.search(where.get("link", ""))
        photoId=int(m.group(1)) if m else None

        menu=wx.Menu()
        select=menu.Append(wx.ID_ANY, f"Select Photo {photoId}" if photoId else "Select Photo")
        menu.Enable(select.GetId(), photoId is not None)
        menu.AppendSeparator()
        back=menu.Append(wx.ID_ANY, "Back")
        menu.Enable(back.GetId(), self.Browser.CanGoBack())
        forward=menu.Append(wx.ID_ANY, "Forward")
        menu.Enable(forward.GetId(), self.Browser.CanGoForward())
        reload=menu.Append(wx.ID_ANY, "Reload")

        chosen=self.GetPopupMenuSelectionFromUser(menu, self.ScreenToClient(wx.GetMousePosition()))
        menu.Destroy()
        if chosen == select.GetId():
            self.SelectPhoto(photoId)
        elif chosen == back.GetId():
            self.Browser.GoBack()
        elif chosen == forward.GetId():
            self.Browser.GoForward()
        elif chosen == reload.GetId():
            self.Browser.Reload()

    def SelectPhoto(self, photoId: int) -> None:
        self.SetStatusText(f"Fetching photo {photoId}...")
        try:
            with wx.BusyCursor():
                photo=Photo(photoId)
        except FPPError as e:
            self.SetStatusText("")
            wx.MessageBox(str(e), "FancyPhotoPicker", wx.OK|wx.ICON_ERROR, self)
            return

        with PhotoDialog(self, photo, self.Settings) as dlg:
            result=dlg.ShowModal()
            SaveWindowPlace(self.Settings, "PhotoDialog", dlg)
            WriteSettings(self.Settings)
            if result == wx.ID_OK:
                self.SetStatusText(f"On the clipboard: {dlg.Wikitext}")
            else:
                self.SetStatusText("")

    def OnClose(self, event: wx.CloseEvent) -> None:
        SaveWindowPlace(self.Settings, "MainWindow", self)
        if not self.IsIconized():
            self.Settings["MainWindowMaximized"]=self.IsMaximized()
        WriteSettings(self.Settings)
        event.Skip()


def main() -> None:
    app=wx.App()
    MainFrame().Show()
    app.MainLoop()


if __name__ == "__main__":
    main()

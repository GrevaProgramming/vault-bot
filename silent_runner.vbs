Set WshShell = CreateObject("WScript.Shell")
Set FSO = CreateObject("Scripting.FileSystemObject")
VaultPath = FSO.GetParentFolderName(WScript.ScriptFullName)
WatchScript = FSO.BuildPath(VaultPath, "watch_inbox.ps1")
WshShell.Run "powershell.exe -ExecutionPolicy Bypass -NoProfile -WindowStyle Hidden -File """ & WatchScript & """", 0, False

' Relay 3.2 启动(需 pythonw.exe 在 PATH)
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("Shell.Application")
sh.ShellExecute "pythonw.exe", """" & dir & "\main.py""", dir, "", 0

Set fso = CreateObject("Scripting.FileSystemObject")
rootDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = rootDir & "\.venv\Scripts\pythonw.exe"
appPy = rootDir & "\app.py"

Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = rootDir
shell.Run """" & pythonw & """ """ & appPy & """", 0, False

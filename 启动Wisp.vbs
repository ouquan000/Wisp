Set fso = CreateObject("Scripting.FileSystemObject")
rootDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = rootDir & "\.venv\Scripts\pythonw.exe"
appPy = rootDir & "\app.py"

Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = rootDir
' Use 1 (SW_SHOWNORMAL) because pythonw.exe has no console window; 0 (SW_HIDE) hides the GUI window!
shell.Run """" & pythonw & """ """ & appPy & """", 1, False

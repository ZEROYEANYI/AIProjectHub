Option Explicit
Dim shell, fso, scriptPath, target, command
If WScript.Arguments.Count < 2 Then WScript.Quit 1
scriptPath = WScript.Arguments(0)
target = WScript.Arguments(1)
If Len(Trim(scriptPath)) = 0 Or Len(Trim(target)) = 0 Then WScript.Quit 1
Set fso = CreateObject("Scripting.FileSystemObject")
If Not fso.FileExists(scriptPath) Then WScript.Quit 1
Set shell = CreateObject("WScript.Shell")
command = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & scriptPath & """ """ & target & """"
shell.Run command, 0, False

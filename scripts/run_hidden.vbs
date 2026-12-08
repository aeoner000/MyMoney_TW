' MyMoney_TW: run a task without a console window (used by Windows Task Scheduler).
' This file must stay ASCII-only (VBScript reads it in the system code page).
'   wscript.exe //B //Nologo scripts\run_hidden.vbs sync       -> scripts\sync_once.py, summary appended to log\sync_once.log
'   wscript.exe //B //Nologo scripts\run_hidden.vbs dashboard  -> Streamlit dashboard at http://localhost:8501
' The dashboard always uses port 8501: if it is busy (another dashboard is open) it exits instead of moving.
' Broker SDK messages may contain personal data, so stderr and dashboard output are discarded, never logged.
Option Explicit

Dim fso, shell, root, py, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
py = """" & root & "\.venv\Scripts\python.exe"""

If WScript.Arguments.Count <> 1 Then WScript.Quit 2
Select Case WScript.Arguments(0)
  Case "sync"
    If Not fso.FolderExists(root & "\log") Then fso.CreateFolder(root & "\log")
    cmd = "cmd /c cd /d """ & root & """ && " & py & " -X utf8 scripts\sync_once.py >> log\sync_once.log 2>nul"
  Case "dashboard"
    cmd = "cmd /c cd /d """ & root & """ && " & py & " -m streamlit run dashboard\app.py --server.headless true --server.port 8501 >nul 2>&1"
  Case Else
    WScript.Quit 2
End Select

WScript.Quit shell.Run(cmd, 0, True)

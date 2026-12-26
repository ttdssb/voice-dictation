Option Explicit

Dim fso, shell, env, scriptDir, pythonwPath, cmd

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = scriptDir

Set env = shell.Environment("Process")
If fso.FolderExists("D:\CACHE") Then
    If Len(Trim(env("HF_HOME"))) = 0 Then
        env("HF_HOME") = "D:\CACHE\huggingface"
    End If
    If Len(Trim(env("MODELSCOPE_CACHE"))) = 0 Then
        env("MODELSCOPE_CACHE") = "D:\CACHE\modelscope"
    End If
    If Len(Trim(env("TORCH_HOME"))) = 0 Then
        env("TORCH_HOME") = "D:\CACHE\torch"
    End If
    If Len(Trim(env("HF_ENDPOINT"))) = 0 Then
        env("HF_ENDPOINT") = "https://hf-mirror.com"
    End If
End If

pythonwPath = fso.BuildPath(scriptDir, ".venv\Scripts\pythonw.exe")
If Not fso.FileExists(pythonwPath) Then
    MsgBox "Virtual environment not found:" & vbCrLf & pythonwPath & vbCrLf & vbCrLf & _
           "Please run start_voice_dictation.bat or install dependencies with uv first.", _
           vbCritical, "Voice Dictation Launcher"
    WScript.Quit 1
End If

cmd = """" & pythonwPath & """ -m voice_dictation"
shell.Run cmd, 0, False

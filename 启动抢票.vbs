Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = folder
sh.Run """" & fso.BuildPath(folder, "Æô¶¯ÇÀÆ±.pyw") & """", 0, False

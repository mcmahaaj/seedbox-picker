@echo off
REM Manual updater: downloads the latest Seedbox Picker files using Windows' own HTTPS.
REM files.txt lists every file the app needs; fetch it first, then each file in it.
cd /d "%~dp0"
powershell -NoProfile -Command "$u='https://raw.githubusercontent.com/mcmahaaj/seedbox-picker/main/'; Invoke-WebRequest -UseBasicParsing ($u+'files.txt') -OutFile 'files.txt.new'; $names=@('files.txt')+(Get-Content 'files.txt.new' | ForEach-Object { ($_ -split '#')[0].Trim() } | Where-Object { $_ -and $_ -notmatch '^[\\/]|\.\.|:' }); foreach($f in $names){ if($f -eq 'files.txt'){ Move-Item -Force 'files.txt.new' 'files.txt'; continue }; $d=Split-Path $f; if($d){ New-Item -ItemType Directory -Force $d | Out-Null }; Invoke-WebRequest -UseBasicParsing ($u+$f) -OutFile ($f+'.new'); Move-Item -Force ($f+'.new') $f }; Write-Host 'Updated. Close the app window and run start.bat.'"
pause

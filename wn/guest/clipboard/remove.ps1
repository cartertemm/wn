$Folder = 'C:\ProgramData\wn\clipboard'
$Program = Join-Path (Join-Path $env:ProgramFiles 'wn') 'wn-clipboard.exe'
$ProcessName = 'wn-clipboard'
$TaskName = 'wn-clipboard'

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
	Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
	Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}
Get-Process -Name $ProcessName -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Milliseconds 500
if (Test-Path -LiteralPath $Program) { Remove-Item -LiteralPath $Program -Force }
if (Test-Path -LiteralPath $Folder) {
	if ((Get-Item -LiteralPath $Folder -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
		[IO.Directory]::Delete($Folder)
	} else {
		Remove-Item -LiteralPath $Folder -Recurse -Force
	}
}
Write-Output ('wn-result: ' + (@{ removed = [bool]$task } | ConvertTo-Json -Compress))

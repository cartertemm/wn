$Folder = 'C:\ProgramData\wn\clipboard'
$ConfigFile = Join-Path $Folder 'clipboard.conf'
$SourceFile = Join-Path $Folder 'wn-clipboard.cs'
$InstallFolder = Join-Path $env:ProgramFiles 'wn'
$Program = Join-Path $InstallFolder 'wn-clipboard.exe'
$ProcessName = 'wn-clipboard'
$TaskName = 'wn-clipboard'
$Compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$UsersSid = 'S-1-5-32-545'
$RestartCount = 999
$RestartMinutes = 1
$StartWaitSeconds = 10
$Utf8 = New-Object System.Text.UTF8Encoding $false

[IO.Directory]::CreateDirectory($Folder) | Out-Null
if ((Get-Item -LiteralPath $Folder -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "$Folder is a link or mount point" }
$users = New-Object Security.Principal.SecurityIdentifier $UsersSid
$acl = Get-Acl -LiteralPath $Folder
$acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule $users, 'ReadAndExecute', 'ContainerInherit, ObjectInherit', 'None', 'Allow'))
Set-Acl -LiteralPath $Folder -AclObject $acl

$source = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Params.source))
$current = if (Test-Path -LiteralPath $SourceFile) { [IO.File]::ReadAllText($SourceFile, $Utf8) } else { $null }
$compile = ($current -ne $source) -or -not (Test-Path -LiteralPath $Program)
if ($compile) {
	Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
	Get-Process -Name $ProcessName -ErrorAction SilentlyContinue | Stop-Process -Force
	Start-Sleep -Milliseconds 500
	[IO.Directory]::CreateDirectory($InstallFolder) | Out-Null
	[IO.File]::WriteAllText($SourceFile, $source, $Utf8)
	$output = & $Compiler /nologo /optimize /target:winexe /reference:System.Windows.Forms.dll "/out:$Program" $SourceFile 2>&1
	if ($LASTEXITCODE -ne 0) { throw "csc failed with exit code ${LASTEXITCODE}: $($output -join ' ')" }
}
$config = "host={0}`r`nport={1}`r`ntoken={2}`r`n" -f $Params.host, $Params.port, $Params.token
$configChanged = -not (Test-Path -LiteralPath $ConfigFile) -or [IO.File]::ReadAllText($ConfigFile, $Utf8) -ne $config
[IO.File]::WriteAllText($ConfigFile, $config, $Utf8)
if ($configChanged -and -not $compile) {
	Get-Process -Name $ProcessName -ErrorAction SilentlyContinue | Stop-Process -Force
}

$group = $users.Translate([Security.Principal.NTAccount]).Value
$a = New-ScheduledTaskAction -Execute $Program
$p = New-ScheduledTaskPrincipal -GroupId $group -RunLevel Limited
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount $RestartCount -RestartInterval (New-TimeSpan -Minutes $RestartMinutes) -MultipleInstances Parallel
$t = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName $TaskName -Action $a -Principal $p -Settings $s -Trigger $t -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

$sessions = 0
for ($second = 0; $second -lt $StartWaitSeconds; $second++) {
	$sessions = @(Get-Process -Name $ProcessName -ErrorAction SilentlyContinue).Count
	if ($sessions -gt 0) { break }
	Start-Sleep -Seconds 1
}
Write-Output ('wn-result: ' + (@{ compiled = [bool]$compile; running = $sessions } | ConvertTo-Json -Compress))

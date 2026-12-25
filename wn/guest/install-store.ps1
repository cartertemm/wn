# Installs the Microsoft Store on editions of Windows that don't include it, such as IoT Enterprise LTSC.
# wsreset -i installs the Store in the background, so this waits until Windows lists the package.
# Run as administrator in the session of the user who gets the Store.

$ErrorActionPreference = 'Stop'
$StorePackage = 'Microsoft.WindowsStore'
$PollSeconds = 5
$TimeoutSeconds = 600

function Test-Store {
	[bool](Get-AppxPackage -Name $StorePackage | Where-Object Status -eq 'Ok')
}

try {
	if (Test-Store) {
		Write-Host 'install-store: the Microsoft Store is already installed'
		exit 0
	}
	Start-Process -FilePath "$env:SystemRoot\System32\WSReset.exe" -ArgumentList '-i'
	$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
	while ((Get-Date) -lt $deadline) {
		Start-Sleep -Seconds $PollSeconds
		if (Test-Store) {
			Write-Host 'install-store: installed the Microsoft Store'
			exit 0
		}
	}
	Write-Host "install-store: the Microsoft Store did not install within $TimeoutSeconds seconds"
} catch {
	Write-Host "install-store: $_"
}
exit 1

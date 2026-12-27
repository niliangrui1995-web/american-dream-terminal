$ErrorActionPreference = 'Stop'
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
$linkPath = Join-Path $desktop '美国梦.lnk'
$python = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
$entry = Join-Path $PSScriptRoot 'desktop.pyw'
$icon = Join-Path $PSScriptRoot 'web\dream.ico'
foreach ($file in @($python,$entry,$icon)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "缺少文件 $file"
    }
}
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut($linkPath)
if ((Test-Path -LiteralPath $linkPath) -and ($link.TargetPath -ne $python -or $link.Arguments -notlike '*desktop.pyw*')) {
    throw "桌面已有另一个同名快捷方式，未覆盖。"
}
$link.TargetPath = $python
$link.Arguments = '-B -X utf8 "' + $entry + '"'
$link.WorkingDirectory = $PSScriptRoot
$link.IconLocation = "$icon,0"
$link.Description = '美国梦 · 美股日线与指数行情'
$link.WindowStyle = 1
$link.Save()
$check = $shell.CreateShortcut($linkPath)
if ($check.TargetPath -ne $python -or $check.WorkingDirectory -ne $PSScriptRoot -or $check.Arguments -ne $link.Arguments -or $check.IconLocation.Split(',')[0] -ne $icon) {
    throw '快捷方式校验失败'
}
Write-Output $linkPath

[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$desktopPath = [Environment]::GetFolderPath('Desktop')

if ([string]::IsNullOrWhiteSpace($desktopPath)) {
    throw 'Windows did not return a Desktop folder for the current user.'
}

$shell = New-Object -ComObject WScript.Shell
Add-Type -AssemblyName System.Drawing
$iconDirectory = Join-Path $repoRoot '.runtime\desktop-icons'
New-Item -Path $iconDirectory -ItemType Directory -Force | Out-Null

function Write-TerminalIcon([string]$Path, [string]$Workspace, [bool]$Start) {
    $size = 64
    $bitmap = [System.Drawing.Bitmap]::new($size, $size)
    $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
    $backgroundColor = if ($Workspace -eq 'Live') { '#173BA1' } else { '#583187' }
    $background = [System.Drawing.SolidBrush]::new([System.Drawing.ColorTranslator]::FromHtml($backgroundColor))
    $actionColor = if ($Start) { '#007641' } else { '#BC2535' }
    $action = [System.Drawing.SolidBrush]::new([System.Drawing.ColorTranslator]::FromHtml($actionColor))
    $font = [System.Drawing.Font]::new('Segoe UI', 29, [System.Drawing.FontStyle]::Bold, [System.Drawing.GraphicsUnit]::Pixel)
    $stream = [System.IO.MemoryStream]::new()
    try {
        $graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
        $graphics.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
        $graphics.FillEllipse($background, 1, 1, 60, 60)
        $graphics.DrawString($Workspace.Substring(0, 1), $font, [System.Drawing.Brushes]::White, 13, 13)
        $graphics.FillEllipse([System.Drawing.Brushes]::White, 33, 33, 31, 31)
        $graphics.FillEllipse($action, 36, 36, 25, 25)
        if ($Start) {
            $points = [System.Drawing.Point[]]@(
                [System.Drawing.Point]::new(44, 42)
                [System.Drawing.Point]::new(55, 48)
                [System.Drawing.Point]::new(44, 55)
            )
            $graphics.FillPolygon([System.Drawing.Brushes]::White, $points)
        } else {
            $graphics.FillRectangle([System.Drawing.Brushes]::White, 43, 43, 11, 11)
        }
        $bitmap.Save($stream, [System.Drawing.Imaging.ImageFormat]::Png)
        $png = $stream.ToArray()
        # Windows ICO supports a PNG image preceded by one icon directory entry.
        $writer = [System.IO.BinaryWriter]::new([System.IO.File]::Create($Path))
        try {
            $writer.Write([byte[]]@(0, 0, 1, 0, 1, 0, $size, $size, 0, 0, 1, 0, 32, 0))
            $writer.Write([uint32]$png.Length)
            $writer.Write([uint32]22)
            $writer.Write($png)
        } finally { $writer.Dispose() }
    } finally {
        $stream.Dispose()
        $font.Dispose()
        $action.Dispose()
        $background.Dispose()
        $graphics.Dispose()
        $bitmap.Dispose()
    }
}

function New-TerminalShortcut {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Launcher,
        [Parameter(Mandatory = $true)][string]$Description,
        [Parameter(Mandatory = $true)][string]$Icon,
        [string]$LauncherOption
    )

    $launcherPath = Join-Path $repoRoot $Launcher
    if (-not (Test-Path -LiteralPath $launcherPath)) {
        throw "Launcher not found: $launcherPath"
    }

    $shortcutPath = Join-Path $desktopPath "$Name.lnk"
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = $env:ComSpec
    $shortcut.Arguments = '/c ""' + $launcherPath + '"' + $(if ($LauncherOption) { " $LauncherOption" }) + '"'
    $shortcut.WorkingDirectory = $repoRoot
    $shortcut.Description = $Description
    $shortcut.WindowStyle = 1
    $shortcut.IconLocation = "$Icon,0"
    $shortcut.Save()

    Write-Host "Created desktop shortcut: $shortcutPath" -ForegroundColor Green
}

foreach ($workspace in @('Live', 'Paper')) {
    foreach ($action in @('Start', 'Stop')) {
        $icon = Join-Path $iconDirectory "$workspace-$action.ico"
        Write-TerminalIcon $icon $workspace ($action -eq 'Start')
        $launcher = if ($workspace -eq 'Live') { "$action Trading Terminal.cmd" } else { "$action Paper Research.cmd" }
        $option = if ($workspace -eq 'Live') { 'live' } else { '' }
        $label = if ($workspace -eq 'Live') { 'Kotak Neo Live' } else { 'Paper Trade' }
        New-TerminalShortcut -Name "$label - $action" -Launcher $launcher `
            -Description "$action only the Kotak Neo $workspace workspace" -Icon $icon -LauncherOption $option
    }
}

# Remove superseded shortcuts only when they still target this checkout.
foreach ($action in @('Start', 'Stop')) {
    $superseded = @{
        'Kotak Neo Terminal' = "$action Trading Terminal.cmd"
        'Kotak Neo Paper' = "$action Paper Research.cmd"
    }
    foreach ($label in $superseded.Keys) {
        $legacyPath = Join-Path $desktopPath "$label - $action.lnk"
        if (Test-Path -LiteralPath $legacyPath -PathType Leaf) {
            $legacy = $shell.CreateShortcut($legacyPath)
            $legacyLauncher = Join-Path $repoRoot $superseded[$label]
            if ($legacy.TargetPath -eq $env:ComSpec -and $legacy.Arguments -eq ('/c ""' + $legacyLauncher + '""')) {
                Remove-Item -LiteralPath $legacyPath
            }
        }
    }
}

Write-Host 'Pick the Live or Paper shortcut on the virtual desktop where you want to start that workspace.'

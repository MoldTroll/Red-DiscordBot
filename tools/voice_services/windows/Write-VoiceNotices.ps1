#requires -Version 5.1
[CmdletBinding()]
param([Parameter(Mandatory)][string] $Desktop)

$ErrorActionPreference = 'Stop'
$root = (Get-Item -LiteralPath $Desktop).FullName
$worker = Join-Path $root 'worker'
if (!(Test-Path -LiteralPath "$worker/RedVoice.Worker.deps.json" -PathType Leaf)) {
    throw '워커의 게시 종속성 목록이 없습니다.'
}
foreach ($role in 'STT', 'TTS') {
    if ((Test-Path -LiteralPath "$root/RedVoice$role.exe") -and
        !(Test-Path -LiteralPath "$root/RedVoice$role.deps.json" -PathType Leaf)) {
        throw '트레이의 게시 종속성 목록이 없습니다.'
    }
}

# 기존 메뉴 방식은 워커만, WinUI는 트레이와 워커의 실제 게시 버전을 함께 사용한다.
$packages = @{}
foreach ($file in Get-ChildItem -LiteralPath $root, $worker -Filter '*.deps.json' -File) {
    $deps = [IO.File]::ReadAllText($file.FullName) | ConvertFrom-Json
    foreach ($entry in $deps.libraries.PSObject.Properties) {
        $key = $entry.Name
        if ($entry.Value.type -eq 'project') { continue }
        switch ($entry.Value.type) {
            'runtimepack' { $key = $key -replace '^runtimepack\.', '' }
            'package' {}
            'reference' {
                if ($key -notlike 'Microsoft.Web.WebView2.Core.Projection/*') { throw "알 수 없는 참조 $key" }
                $key = $key.Replace('.Core.Projection/', '/')
            }
            default { throw "알 수 없는 종속성 $key" }
        }
        if ($key -notmatch '\A[A-Za-z0-9][A-Za-z0-9_.-]*/[0-9][A-Za-z0-9.+-]*\z') {
            throw '패키지 이름이나 버전이 잘못되었습니다.'
        }
        $packages[$key] = $true
    }
}

$cache = $env:NUGET_PACKAGES
if (!$cache) {
    $line = dotnet nuget locals global-packages --list --force-english-output | Select-Object -Last 1
    if ($LASTEXITCODE -or $line -notmatch '^global-packages: (.+)$') { throw 'NuGet 캐시를 찾지 못했습니다.' }
    $cache = $Matches[1]
}
function Read-VoiceNotice([string] $Package, [string] $Name) {
    $path = Join-Path $cache ($Package.ToLowerInvariant() + '/' + $Name)
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { throw "고지 파일 누락 $Package $Name" }
    $value = [IO.File]::ReadAllText($path, [Text.UTF8Encoding]::new($false, $true))
    if ([string]::IsNullOrWhiteSpace($value)) { throw "빈 고지 파일 $Package $Name" }
    return $value
}

# NuGet이 SPDX 식만 제공하는 경우 같은 배포본의 .NET 패키지에서 전문을 가져온다.
$runtime = $packages.Keys | Where-Object { $_ -like 'Microsoft.NETCore.App.Runtime.*' } | Select-Object -First 1
$aspnet = $packages.Keys | Where-Object { $_ -like 'Microsoft.AspNetCore.App.Runtime.*' } | Select-Object -First 1
if (!$runtime -or !$aspnet) { throw '게시한 .NET 런타임 종속성을 확인하세요.' }
$mit = Read-VoiceNotice $runtime 'LICENSE.TXT'
$notices = Read-VoiceNotice $aspnet 'THIRD-PARTY-NOTICES.TXT'
$apache = [regex]::Match($notices, '(?ms)^[ \t]*Apache License\s+Version 2\.0,\s+January 2004\b.*?END OF TERMS AND CONDITIONS.*?limitations under the License\.').Value

$html = [Text.StringBuilder]::new()
[void]$html.AppendLine(@'
<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><title>RedVoice 제3자 라이선스와 고지</title>
<style>body{max-width:64rem;margin:auto;padding:2rem;font:1rem/1.5 system-ui}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>
</head><body><h1>RedVoice 제3자 라이선스와 고지</h1><ul>
'@)
$ordered = $packages.Keys | Sort-Object
foreach ($key in $ordered) {
    [void]$html.AppendLine("<li><a href='#$key'>$($key.Replace('/', ' '))</a></li>")
}
[void]$html.AppendLine('</ul>')

# 같은 원문을 여러 패키지가 제공하면 첫 번째 원문으로 연결한다.
$seen = [Collections.Generic.Dictionary[string,int]]::new([StringComparer]::Ordinal)
function Add-VoiceNotice([string] $Label, [string] $Text) {
    if ([string]::IsNullOrWhiteSpace($Text)) { throw "라이선스 전문이 없습니다. $Label" }
    $title = [Net.WebUtility]::HtmlEncode($Label)
    if ($seen.ContainsKey($Text)) {
        [void]$html.AppendLine("<p><a href='#n$($seen[$Text])'>$title 원문</a></p>")
    } else {
        $index = $seen.Count
        $seen.Add($Text, $index)
        [void]$html.AppendLine("<h3 id='n$index'>$title</h3><pre>$([Net.WebUtility]::HtmlEncode($Text))</pre>")
    }
}

foreach ($key in $ordered) {
    $id, $version = $key.Split('/')
    $metadata = ([xml](Read-VoiceNotice $key "$id.nuspec")).package.metadata
    if ($metadata.id -ne $id -or $metadata.version -ne $version) { throw "NuGet 메타데이터 불일치 $key" }
    [void]$html.AppendLine("<h2 id='$key'>$id $version</h2><p>$([Net.WebUtility]::HtmlEncode($metadata.copyright))</p>")
    if ($id -eq 'Microsoft.Web.WebView2') {
        [void]$html.AppendLine('<p>Microsoft.Web.WebView2.Core.Projection 포함</p>')
    }
    $license = $metadata.license
    if ($license.type -eq 'file' -and $license.InnerText -match '^LICENSE(\.txt)?$') {
        Add-VoiceNotice $license.InnerText (Read-VoiceNotice $key $license.InnerText)
    } elseif ($license.type -eq 'expression' -and $license.InnerText -eq 'MIT') {
        Add-VoiceNotice 'MIT' $mit
    } elseif ($license.type -eq 'expression' -and $license.InnerText -eq 'Apache-2.0') {
        Add-VoiceNotice 'Apache-2.0' $apache
    } elseif ($id -eq 'Microsoft.Windows.SDK.NET.Ref' -and $metadata.licenseUrl -eq 'https://aka.ms/WinSDKLicenseURL') {
        Add-VoiceNotice 'Windows SDK 라이선스 안내' $metadata.licenseUrl
    } else {
        throw "지원하지 않는 라이선스 $key"
    }

    # 현재 배포하는 패키지의 별도 고지 파일은 누락된 경우 빌드를 중지한다.
    if ($id -like 'Microsoft.ML.OnnxRuntime*') {
        $name = 'ThirdPartyNotices.txt'
    } elseif ($id -in 'Microsoft.Web.WebView2', 'Microsoft.WindowsAppSDK.WinUI') {
        $name = 'NOTICE.txt'
    } elseif ($id -like 'Microsoft.*.App.Runtime.*' -or $id -in 'System.Numerics.Tensors',
              'Microsoft.Extensions.Logging.Abstractions', 'Microsoft.Extensions.DependencyInjection.Abstractions') {
        $name = 'THIRD-PARTY-NOTICES.TXT'
    } else {
        continue
    }
    Add-VoiceNotice $name (Read-VoiceNotice $key $name)
}
[void]$html.AppendLine('</body></html>')
[IO.File]::WriteAllText((Join-Path $root 'THIRD-PARTY-NOTICES.html'), $html.ToString())

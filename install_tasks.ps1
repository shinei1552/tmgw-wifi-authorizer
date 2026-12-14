# install_tasks.ps1
# tmgw_auth.py を自動で動かすタスクを、タスクスケジューラに2つ登録する。
#
#   TMGW WiFi Authorizer           学内WiFi（-Ssids で指定）に接続したとき。結果を通知する
#   TMGW WiFi Authorizer Periodic  5分ごと。通知なし。学内WiFi以外ではすぐ終わる
#
# 使い方（管理者権限は不要）:
#   powershell -ExecutionPolicy Bypass -File .\install_tasks.ps1
#   powershell -ExecutionPolicy Bypass -File .\install_tasks.ps1 -Ssids TAMAGAWA21,TAMAGAWA22,TAMAGAWA23
#   powershell -ExecutionPolicy Bypass -File .\install_tasks.ps1 -Uninstall
param(
    [string[]]$Ssids = @('TAMAGAWA21', 'TAMAGAWA22'),
    [string]$Pythonw,
    [int]$IntervalMinutes = 5,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'
$names = 'TMGW WiFi Authorizer', 'TMGW WiFi Authorizer Periodic'

foreach ($n in $names) {
    if (Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $n -Confirm:$false
        Write-Host "削除しました: $n"
    }
}
if ($Uninstall) { return }

$script = Join-Path $PSScriptRoot 'tmgw_auth.py'
if (-not (Test-Path $script)) { throw "tmgw_auth.py が見つかりません: $script" }

# ウィンドウを出さずに動かすため pythonw.exe を使う
if (-not $Pythonw) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { throw 'pythonw.exe が見つかりません。-Pythonw でフルパスを指定してください。' }
    $Pythonw = $cmd.Source
}

function Escape-Xml([string]$s) { [Security.SecurityElement]::Escape($s) }

function New-TaskXml([string]$desc, [string]$triggers, [string]$extraArgs, [string]$limit) {
    $exe = Escape-Xml $Pythonw
    $arg = Escape-Xml ('"' + $script + '"' + $extraArgs)
    $wd = Escape-Xml $PSScriptRoot
    @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>$(Escape-Xml $desc)</Description></RegistrationInfo>
  <Triggers>$triggers</Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>$limit</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec><Command>$exe</Command><Arguments>$arg</Arguments><WorkingDirectory>$wd</WorkingDirectory></Exec></Actions>
</Task>
"@
}

# 接続イベント（NetworkProfile の EventID 10000）のうち、指定した SSID のものだけに反応させる
$cond = ($Ssids | ForEach-Object { "Data[@Name='Description']='$_'" }) -join ' or '
$xpath = "*[System[Provider[@Name='Microsoft-Windows-NetworkProfile'] and EventID=10000]] and *[EventData[$cond]]"
$query = "<QueryList><Query Id=`"0`" Path=`"Microsoft-Windows-NetworkProfile/Operational`"><Select Path=`"Microsoft-Windows-NetworkProfile/Operational`">$xpath</Select></Query></QueryList>"
$eventTrigger = "<EventTrigger><Enabled>true</Enabled><Subscription>$(Escape-Xml $query)</Subscription><Delay>PT3S</Delay></EventTrigger>"

$start = (Get-Date).ToString('yyyy-MM-ddTHH:mm:ss')
$timeTrigger = "<TimeTrigger><Enabled>true</Enabled><StartBoundary>$start</StartBoundary><Repetition><Interval>PT${IntervalMinutes}M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition></TimeTrigger>"

Register-ScheduledTask -TaskName $names[0] -Xml (New-TaskXml "学内WiFi 自動認証（$($Ssids -join '/') 接続時・結果を通知）" $eventTrigger ' --notify' 'PT3M') | Out-Null
Register-ScheduledTask -TaskName $names[1] -Xml (New-TaskXml "学内WiFi 自動認証（${IntervalMinutes}分ごと・通知なし・学内WiFi以外では即終了）" $timeTrigger '' 'PT2M') | Out-Null

Write-Host "登録しました: $($names -join ', ')"
Write-Host "  Python : $Pythonw"
Write-Host "  Script : $script"
Write-Host "  SSID   : $($Ssids -join ', ')"

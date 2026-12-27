#Requires -Version 5.1
<#
.SYNOPSIS
    使用 Nuitka 将 wechat-scheduler 打包为免安装 Windows 独立绿色版（不含任何个人配置、日志或截图）。
#>
$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectDir

$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    throw "未找到虚拟环境：$PythonExe"
}

$BuildRoot = Join-Path $ProjectDir "build\nuitka"
$DistRoot = Join-Path $ProjectDir "dist"
$AppName = "wechat-scheduler"
$ReleaseDir = Join-Path $DistRoot $AppName
$ZipPath = Join-Path $DistRoot "$AppName-win64.zip"

$UiaDll = Join-Path $ProjectDir ".venv\Lib\site-packages\uiautomation\bin\UIAutomationClient_VC140_X64.dll"
if (-not (Test-Path $UiaDll)) {
    throw "未找到 uiautomation 依赖 DLL：$UiaDll"
}

Write-Host "[1/5] 预热 comtypes.gen (UIAutomationCore)..." -ForegroundColor Cyan
& $PythonExe -c "import uiautomation as auto; auto.GetRootControl(); import comtypes.gen.UIAutomationClient; print('comtypes.gen ready')"
if ($LASTEXITCODE -ne 0) {
    throw "预热 comtypes.gen 失败"
}

Write-Host "[2/5] 清理旧的发布目录..." -ForegroundColor Cyan
if (Test-Path $ReleaseDir) { Remove-Item -Recurse -Force $ReleaseDir }
if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
New-Item -ItemType Directory -Force -Path $BuildRoot, $DistRoot | Out-Null

Write-Host "[3/5] 使用 Nuitka 编译 gui.py（--standalone，MSVC）..." -ForegroundColor Cyan
$NuitkaArgs = @(
    "-m", "nuitka",
    "--standalone",
    "--msvc=latest",
    "--windows-console-mode=disable",
    "--enable-plugin=tk-inter",
    "--include-package=comtypes.gen",
    "--include-module=PIL.ImageGrab",
    "--include-module=PIL.PngImagePlugin",
    "--include-data-files=$UiaDll=uiautomation/bin/UIAutomationClient_VC140_X64.dll",
    "--nofollow-import-to=pytest,unittest,test_sleep,test_time_fields,main",
    "--assume-yes-for-downloads",
    "--remove-output",
    "--output-dir=$BuildRoot",
    "--output-filename=$AppName.exe",
    "--product-name=WeChat Scheduler",
    "--file-description=WeChat Scheduled Message Tool",
    "--file-version=1.0.0.0",
    "--product-version=1.0.0.0",
    "gui.py"
)

& $PythonExe @NuitkaArgs
if ($LASTEXITCODE -ne 0) {
    throw "Nuitka 编译失败（退出码：$LASTEXITCODE）"
}

$CompiledDist = Join-Path $BuildRoot "gui.dist"
if (-not (Test-Path $CompiledDist)) {
    throw "未找到编译输出目录：$CompiledDist"
}

Write-Host "[4/5] 组装干净的发布目录（不含个人配置/日志/截图）..." -ForegroundColor Cyan
Move-Item -Path $CompiledDist -Destination $ReleaseDir

# 生成空白且干净的初始配置，绝不复制开发目录的 tasks.yaml / state.json / logs
$CleanTasksYaml = @"
# 微信定时消息配置（可在图形界面中新建和管理任务，修改后自动保存）
settings: {}
tasks: []
"@
[System.IO.File]::WriteAllText(
    (Join-Path $ReleaseDir "tasks.yaml"),
    $CleanTasksYaml,
    (New-Object System.Text.UTF8Encoding($false))
)

$CleanReadme = @"
微信定时消息（Windows 绿色免安装版）
====================================

一、使用方法
1. 将整个文件夹解压到任意有写入权限的目录（如桌面或 D 盘，不要直接在压缩包内运行）。
2. 确保电脑版微信已登录，并保持发送快捷键为 Enter（可在软件「设置」中修改）。
3. 双击 wechat-scheduler.exe 启动图形界面。
4. 点击「新建任务」添加联系人备注/群名、消息内容和发送时间，建议先点「校验联系人」确认名称完全匹配，再点击「启动定时」。

二、说明
- 配置文件 tasks.yaml、执行记录 state.json 以及运行日志与截图 logs\ 均保存在本程序同级目录。
- 发送对象名称必须与微信中显示的备注名或群聊名【完全一致】。
- 关闭主窗口会停止所有定时任务。
- 如需在睡眠/锁屏状态下定时唤醒发送，请在「设置」中开启「提前 2 分钟唤醒电脑」，并保持软件运行与微信已登录。
"@
[System.IO.File]::WriteAllText(
    (Join-Path $ReleaseDir "使用说明.txt"),
    $CleanReadme,
    (New-Object System.Text.UTF8Encoding($false))
)

# 防御性校验：确保发布目录里不存在个人日志、状态或截图
foreach ($forbidden in @("state.json", "logs", "README.md", "scheduler_gui.bat", ".venv")) {
    $p = Join-Path $ReleaseDir $forbidden
    if (Test-Path $p) {
        Remove-Item -Recurse -Force $p
    }
}

Write-Host "[5/5] 压缩为便携分发包：$ZipPath" -ForegroundColor Cyan
Compress-Archive -Path $ReleaseDir -DestinationPath $ZipPath -Force

$ExeFile = Join-Path $ReleaseDir "$AppName.exe"
$ZipSizeMB = [math]::Round((Get-Item $ZipPath).Length / 1MB, 2)
Write-Host ""
Write-Host "打包完成！" -ForegroundColor Green
Write-Host "  绿色版目录：$ReleaseDir"
Write-Host "  可执行文件：$ExeFile"
Write-Host "  分发压缩包：$ZipPath ($ZipSizeMB MB)"

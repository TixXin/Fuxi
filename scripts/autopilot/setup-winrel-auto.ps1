# 在 winrel 上给 Fuxi 自动驾驶建一个低权限账号，专门跑 pnpm heavy 转过来的浮屿检查。
# 用管理员 PowerShell 跑一次：
#   .\setup-winrel-auto.ps1 -PublicKey "ssh-ed25519 AAAA... fuxiauto-ci"
# 公钥由 Mac 上的 scripts/autopilot/setup-winrel-auto.sh 打印。可以重复跑：已有的账号和目录不会重建，钥匙会换成这次给的。
# 撤掉：Remove-LocalUser fuxiauto-ci，再删掉 C:\fuyu-runner-auto 和 C:\Users\fuxiauto-ci。
param(
    [Parameter(Mandatory = $true)][string]$PublicKey,
    [string]$User = "fuxiauto-ci",
    [string]$Root = "C:\fuyu-runner-auto",
    [string]$PnpmVersion = "11.9.0"
)
$ErrorActionPreference = "Stop"

if (-not $PublicKey.StartsWith("ssh-ed25519 ")) { throw "公钥格式不对：应以 ssh-ed25519 开头" }

# 1. 普通本地用户（只在 Users 组，不是管理员）
if (-not (Get-LocalUser -Name $User -ErrorAction SilentlyContinue)) {
    $pw = Read-Host -AsSecureString "给 $User 设一个本地密码（只用来建用户配置，之后 SSH 用钥匙登录）"
    New-LocalUser -Name $User -Password $pw -PasswordNeverExpires -AccountNeverExpires `
        -Description "Fuxi autopilot remote checks (pnpm heavy)" | Out-Null
    Add-LocalGroupMember -Group "Users" -Member $User -ErrorAction SilentlyContinue
    $cred = New-Object System.Management.Automation.PSCredential("$env:COMPUTERNAME\$User", $pw)
    Start-Process cmd.exe -ArgumentList "/c exit" -Credential $cred -LoadUserProfile -Wait -WorkingDirectory "C:\"
}
$prof = (Get-CimInstance Win32_UserProfile | Where-Object { $_.LocalPath -like "*\$User" } | Select-Object -First 1).LocalPath
if (-not $prof) { throw "没找到 $User 的用户配置目录" }

# 2. 只放这把钥匙；文件权限只给本人、SYSTEM、管理员（OpenSSH 要求）
$sshDir = Join-Path $prof ".ssh"
New-Item -ItemType Directory -Force $sshDir | Out-Null
$ak = Join-Path $sshDir "authorized_keys"
Set-Content -Path $ak -Value $PublicKey -Encoding ascii
icacls $ak /inheritance:r /grant "${User}:F" "SYSTEM:F" "Administrators:F" | Out-Null

# 3. 检查用的工作目录，只有这个账号能写
New-Item -ItemType Directory -Force $Root | Out-Null
icacls $Root /inheritance:r /grant "${User}:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F" | Out-Null

# 4. pnpm 装到 node.exe 旁边（系统 PATH 上），所有账号都能用；Node 25 起没有 corepack
$nodeDir = Split-Path (Get-Command node.exe).Source
& npm.cmd install -g "pnpm@$PnpmVersion" --prefix $nodeDir | Out-Null

# 5. sshd 若限制了登录用户，提醒加上
$cfg = Join-Path $env:ProgramData "ssh\sshd_config"
if ((Test-Path $cfg) -and (Select-String -Path $cfg -Pattern '^\s*Allow(Users|Groups)' -Quiet)) {
    Write-Warning "sshd_config 里有 AllowUsers/AllowGroups：把 $User 加进去，再 Restart-Service sshd"
}
Write-Host "好了：账号 $User，工作目录 $Root，pnpm $PnpmVersion。Rust 由 Mac 那边用这个账号的 SSH 装（见 setup-winrel-auto.sh 最后的提示）。"

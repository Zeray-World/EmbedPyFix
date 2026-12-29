# -*- coding: utf-8 -*-
"""一键修复并隔离自检 EmbedPyFix 的问题 24：更新嵌入式 Python 配置破坏中文路径。

原问题：
1. 写回 ._pth 用 Set-Content -Encoding ASCII，把非 ASCII 路径（如“插件库”）变成问号。
2. 读取 ._pth 若用 PS 5.1 默认 Get-Content -Raw（按 ANSI/GBK 解码），无 BOM 的 UTF-8 中文行
   在写入前就已变乱码；而 Set-Content -Encoding UTF8 又会写入 BOM 使首行 import site 失效。
   正确做法：读、写都用无 BOM UTF-8（读时 .NET 自动识别并剥掉已有 BOM）。
3. 脚本自身含中文，必须保留 UTF-8 BOM，否则 Windows PowerShell 5.1 按 GBK 解析会乱码。

同时兼容未带 BOM 的“半成品修复”本地文件，会补齐读取编码与脚本 BOM。
幂等：已修好的脚本跳过修改直接自检；自检在临时目录和独立 PowerShell 进程中进行。
"""

import os
import subprocess
import sys
import tempfile

BASE = os.path.dirname(os.path.abspath(__file__))
PS_REL = "fix_embedded_python.ps1"

OLD_SEED = "    Set-Content -LiteralPath $pthPath -Value $seed -Encoding ASCII"
NEW_SEED = "    [IO.File]::WriteAllText($pthPath, $seed, (New-Object Text.UTF8Encoding($false)))"

OLD_READ = "    $text = Get-Content -LiteralPath $pthPath -Raw"
NEW_READ = (
    "    # 用 UTF-8 读取（自动识别并去掉已有 BOM），避免 PS 5.1 默认 ANSI/GBK 把中文路径读成乱码\n"
    "    $text = [IO.File]::ReadAllText($pthPath, (New-Object Text.UTF8Encoding($false)))"
)

OLD_WRITE = """        Set-Content -LiteralPath $pthPath -Value $text -Encoding ASCII
        Ok "已更新 $([IO.Path]::GetFileName($pthPath))" """

NEW_WRITE = """        # 不用 ASCII（会把中文路径替换为 ?），也不用 Set-Content -Encoding UTF8（PS5.1 会加 BOM）。
        # 统一用 .NET UTF8Encoding($false) 写无 BOM UTF-8，首行 import site 不受影响。
        try {
            [IO.File]::WriteAllText($pthPath, $text, (New-Object Text.UTF8Encoding($false)))
            Ok "已更新 $([IO.Path]::GetFileName($pthPath))"
        } catch {
            Bad "写入 $([IO.Path]::GetFileName($pthPath)) 失败: $($_.Exception.Message)"
            Bad "原文件备份在同目录 .bak，可手工改回。"
            exit 1
        }"""


def apply_patches():
    path = os.path.join(BASE, PS_REL)
    raw = open(path, "rb").read()
    text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    changed = False

    if OLD_SEED in text:
        text = text.replace(OLD_SEED, NEW_SEED)
        changed = True

    if OLD_READ in text:
        text = text.replace(OLD_READ, NEW_READ)
        changed = True

    if OLD_WRITE.strip() in text:
        text = text.replace(OLD_WRITE.strip(), NEW_WRITE.strip())
        changed = True

    # 必须含无 BOM UTF-8 写回块；否则视为未知版本
    if "[IO.File]::WriteAllText($pthPath, $text," not in text:
        raise RuntimeError("未找到预期的 ._pth 写回代码，未写入文件。")
    if "UTF8Encoding($false)" not in text:
        raise RuntimeError("未找到 UTF-8 编码设置，未写入文件。")

    has_bom = raw.startswith(b"\xef\xbb\xbf")
    if changed or not has_bom:
        with open(path, "wb") as f:
            f.write(b"\xef\xbb\xbf" + text.encode("utf-8"))
        print("[已修补] %s（UTF-8 无 BOM 读写 ._pth，脚本自身保留 UTF-8 BOM）" % PS_REL)
    else:
        print("[跳过] %s 已包含完整修复" % PS_REL)


PS_SELFTEST = r"""
$ErrorActionPreference = 'Stop'
$target = $env:EMBED_PS_TARGET
$root = $env:EMBED_TEST_ROOT

# 1) 用 Windows PowerShell 5.1 解析整份脚本，确认语法与中文常量正常
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($target, [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) { throw ("PS1 parse errors: " + (($errors | ForEach-Object Message) -join '; ')) }
$strConsts = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.StringConstantExpressionAst] }, $true) | ForEach-Object { $_.Value })
if ($strConsts -notcontains '这个目录里没有 python.exe') { throw "PS1 中文常量解析异常（可能缺 UTF-8 BOM）" }

# 2) 抽取 3/6 中的 if (-not $pthFile) { ... } else { ... } 块，脱离 pip 安装等后续步骤独立执行
$ifAst = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.IfStatementAst] -and $n.Extent.Text.StartsWith('if (-not $pthFile)') }, $true) | Select-Object -First 1
if ($null -eq $ifAst) { throw "未找到 ._pth 处理 if 块" }
$blockText = $ifAst.Extent.Text

function Ok($m) { }
function Warn($m) { }
function Bad($m) { Write-Output "BAD: $m" }

foreach ($case in @('case1', 'case2', 'case3')) {
    $TargetDir = Join-Path $root $case
    $tag = '312'
    $pthFile = Get-ChildItem -LiteralPath $TargetDir -Filter '*._pth' -File -ErrorAction SilentlyContinue | Select-Object -First 1
    Invoke-Expression $blockText
    # 再跑一遍验证幂等（不应抛错也不应改坏内容）
    Invoke-Expression $blockText
    # 把结果复制到统一命名，方便 Python 端按固定路径校验字节
    $outPth = Get-ChildItem -LiteralPath $TargetDir -Filter '*.bak' | Select-Object -First 1
    $dst = Join-Path $root ($case + '_result.pth')
    $realPth = Get-ChildItem -LiteralPath $TargetDir -Filter '*._pth' -File | Select-Object -First 1
    Copy-Item -LiteralPath $realPth.FullName -Destination $dst -Force
}
Write-Output 'PS_TEST_OK'
"""


def _selftest():
    ps_exe = None
    for cand in ("powershell.exe", "powershell"):
        for d in os.environ.get("PATH", "").split(os.pathsep):
            p = os.path.join(d, cand)
            if os.path.isfile(p):
                ps_exe = p
                break
        if ps_exe:
            break
    if not ps_exe:
        raise RuntimeError("找不到 Windows PowerShell (powershell.exe)，无法执行自检")

    target_ps1 = os.path.join(BASE, PS_REL)
    with tempfile.TemporaryDirectory(prefix="embed_pth_test_") as td:
        utf8_nobom = lambda s: s.encode("utf-8")
        case1_raw = "python312.zip\r\n插件库\r\n. \r\n#import site\r\n".encode("utf-8")
        case2_raw = "python312.zip\r\n插件库\r\nLib\\site-packages\r\n# import site\r\n".encode("utf-8")

        os.makedirs(os.path.join(td, "case1"))
        p1 = os.path.join(td, "case1", "python312._pth")
        open(p1, "wb").write(case1_raw)

        os.makedirs(os.path.join(td, "case2"))
        p2 = os.path.join(td, "case2", "python312._pth")
        open(p2, "wb").write(b"\xef\xbb\xbf" + case2_raw)

        os.makedirs(os.path.join(td, "case3"))

        runner = os.path.join(td, "runner.ps1")
        with open(runner, "wb") as f:
            f.write(b"\xef\xbb\xbf" + PS_SELFTEST.replace("\n", "\r\n").encode("utf-8"))

        env = os.environ.copy()
        env["EMBED_PS_TARGET"] = target_ps1
        env["EMBED_TEST_ROOT"] = td
        r = subprocess.run(
            [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", runner],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=60,
        )
        if r.returncode != 0 or "PS_TEST_OK" not in (r.stdout or ""):
            raise RuntimeError("PowerShell 隔离执行失败：\n%s\n%s" % (r.stdout, r.stderr))

        # case1：中文“插件库”完整保留、import site 取消注释、补 Lib\site-packages、无 BOM、备份字节一致
        b1 = open(os.path.join(td, "case1_result.pth"), "rb").read()
        assert not b1.startswith(b"\xef\xbb\xbf"), "case1 输出了 UTF-8 BOM，会导致首行失效"
        assert b"???" not in b1
        s1 = b1.decode("utf-8")
        lines1 = [l.strip() for l in s1.splitlines()]
        assert "插件库" in lines1, "case1 中文模块目录被破坏: %r" % s1
        assert "Lib\\site-packages" in lines1 and "import site" in lines1 and "#import site" not in lines1, s1
        bak1 = open(os.path.join(td, "case1", "python312._pth.bak"), "rb").read()
        assert bak1 == case1_raw, "case1 .bak 备份内容与原始字节不一致"

        # case2：原本带 UTF-8 BOM 的文件也只保留干净文本，不叠加 BOM、中文不变
        b2 = open(os.path.join(td, "case2_result.pth"), "rb").read()
        assert not b2.startswith(b"\xef\xbb\xbf"), "case2 结果带 BOM"
        s2 = b2.decode("utf-8")
        assert s2.count("插件库") == 1, "case2 中文行被重复或改写: %r" % s2
        assert s2.lstrip().startswith("python312.zip"), "case2 首行应仍是 python312.zip: %r" % s2

        # case3：原无 ._pth 新建分支也产出无 BOM UTF-8
        b3 = open(os.path.join(td, "case3_result.pth"), "rb").read()
        assert not b3.startswith(b"\xef\xbb\xbf")
        assert "import site" in b3.decode("utf-8")

    print("[自检通过] PowerShell 5.1 语法/中文 BOM 校验通过")
    print("[自检通过] 含“插件库”的 UTF-8 有无 BOM 配置更新后中文完整、import site 生效、输出无 BOM")


def main():
    apply_patches()
    _selftest()
    print("\n全部修复与隔离自检已完成（未触碰真实 Python 目录或联网）。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        print("\n修复或自检失败: %s" % e)
        sys.exit(1)

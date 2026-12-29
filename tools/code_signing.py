"""自签名代码签名工具链：生成证书、安装信任、签名 EXE。

背景
----
项目原先没有任何代码签名配置，`build_exe.py` 也不调用 signtool。
本模块提供一套**纯 Python 实现**的 Authenticode 签名方案，不依赖
Windows SDK / signtool，适合本地开发与测试分发。

子命令
------
  gen-certs    生成根 CA + 代码签名证书（输出 root.cer / codesign.pfx）
  install      把根证书装入"受信任的根证书颁发机构"，并导入 PFX 私钥
  sign         对指定 EXE 签名，并验证结果
  verify       仅验证指定 EXE 的签名状态
  uninstall    移除证书与信任关系

安全提示
--------
* `.pfx` 含私钥，务必与密码分开保管，且永不提交到版本库。
* 自签名证书只在本机（或手动导入了该根证书的机器）有效。
  分发给其他人时，对方依旧会看到"未知发布者"，安全性上等同未签名。
* 因此本方案仅用于：消除本机/测试环境的"未知发布者"提示、
  以及让 SmartScreen 类提示可被识别为同一发布者。
"""
from __future__ import annotations

import argparse
import datetime
import getpass
import os
import subprocess
import sys
from pathlib import Path

# ── 常量 ─────────────────────────────────────────────────────
ROOT_CA_NAME = "Gacha Helper Local Root CA"
CODE_SIGN_NAME = "Gacha Game Helper (Local Self-Signed)"
ORG_NAME = "Local Development"

DEFAULT_CERT_DIR = Path(__file__).resolve().parent / "signing-certs"
ROOT_CER = "root.cer"
CODESIGN_PFX = "codesign.pfx"


# ── 证书生成 ─────────────────────────────────────────────────
def _require_cryptography():
    """导入 cryptography 并返回所需组件，缺失时给出安装提示。"""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import pkcs12
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise SystemExit(
            "缺少 cryptography 依赖。请运行：pip install cryptography"
        ) from exc
    return (
        x509,
        hashes,
        serialization,
        rsa,
        pkcs12,
        ExtendedKeyUsageOID,
        NameOID,
    )


def build_root_ca(common_name: str = ROOT_CA_NAME, years: int = 5):
    """生成自签名根 CA。

    关键点：**不添加 ExtendedKeyUsage 扩展**。
    New-SelfSignedCertificate 默认会给根证书附上 clientAuth/serverAuth，
    这会让 Authenticode 链校验失败（"证书不适用于请求的用途"）。
    """
    x509, hashes, _, rsa, _, _, NameOID = _require_cryptography()

    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, common_name),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORG_NAME),
        ]
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=365 * years))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    return key, cert


def build_code_signing_cert(root_key, root_cert, years: int = 3):
    """由根 CA 签发代码签名叶证书，EKU 仅含 codeSigning。"""
    x509, hashes, _, rsa, _, ExtendedKeyUsageOID, NameOID = _require_cryptography()

    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, CODE_SIGN_NAME),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORG_NAME),
        ]
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(root_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=365 * years))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=False
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()),
            critical=False,
        )
        .sign(root_key, hashes.SHA256())
    )
    return key, cert


def cmd_gen_certs(args: argparse.Namespace) -> int:
    """生成证书链并写出 root.cer 与 codesign.pfx。"""
    _, _, serialization, _, pkcs12, _, _ = _require_cryptography()

    out_dir = Path(args.cert_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    password = args.password or getpass.getpass("为 codesign.pfx 设置密码: ")
    if not password:
        print("[ERROR] 密码不能为空", file=sys.stderr)
        return 2

    root_key, root_cert = build_root_ca(years=args.root_years)
    cs_key, cs_cert = build_code_signing_cert(root_key, root_cert, years=args.years)

    root_cer = out_dir / ROOT_CER
    root_cer.write_bytes(root_cert.public_bytes(serialization.Encoding.DER))

    pfx_path = out_dir / CODESIGN_PFX
    pfx_path.write_bytes(
        pkcs12.serialize_key_and_certificates(
            name=b"Gacha Game Helper",
            key=cs_key,
            cert=cs_cert,
            cas=[root_cert],
            encryption_algorithm=serialization.BestAvailableEncryption(
                password.encode()
            ),
        )
    )

    print(f"[OK] 根证书    -> {root_cer}")
    print(f"[OK] 签名证书  -> {pfx_path}")
    print(f"     根证书主题 = {root_cert.subject.rfc4514_string()}")
    print(f"     根证书到期 = {root_cert.not_valid_after_utc:%Y-%m-%d}")
    print(f"     签名主题   = {cs_cert.subject.rfc4514_string()}")
    print(f"     签名到期   = {cs_cert.not_valid_after_utc:%Y-%m-%d}")
    print()
    print("下一步：python tools/code_signing.py install")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    """把根证书装入受信任根存储，并导入 pfx 私钥到个人存储。"""
    cert_dir = Path(args.cert_dir)
    root_cer = cert_dir / ROOT_CER
    pfx_path = cert_dir / CODESIGN_PFX

    if not root_cer.exists() or not pfx_path.exists():
        print(
            f"[ERROR] 未找到证书文件，请先运行 gen-certs\n"
            f"        期望: {root_cer} 和 {pfx_path}",
            file=sys.stderr,
        )
        return 2

    # 本机开发环境：根证书装入当前用户的受信任根，无需管理员权限
    r = subprocess.run(
        ["certutil", "-user", "-addstore", "-f", "Root", str(root_cer)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if r.returncode != 0:
        print(f"[ERROR] 根证书导入失败:\n{r.stdout}\n{r.stderr}", file=sys.stderr)
        return 1
    print("[OK] 根证书已装入『受信任的根证书颁发机构』(当前用户)")

    password = args.password or getpass.getpass("请输入 codesign.pfx 密码: ")
    ps = (
        f"$p = ConvertTo-SecureString '{password}' -AsPlainText -Force; "
        f"$c = Import-PfxCertificate -FilePath '{pfx_path}' "
        f"-CertStoreLocation 'Cert:\\CurrentUser\\My' -Password $p; "
        f"Write-Output $c.Thumbprint"
    )
    r = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    thumb = (r.stdout or "").strip().splitlines()
    if r.returncode != 0 or not thumb:
        print(f"[ERROR] PFX 导入失败:\n{r.stdout}\n{r.stderr}", file=sys.stderr)
        return 1
    print(f"[OK] 签名证书已导入个人存储，指纹 = {thumb[-1]}")
    print()
    print("下一步：python tools/code_signing.py sign --exe <路径>")
    return 0


def _find_codesign_cert():
    """在个人存储里按主题查找代码签名证书，返回 PowerShell 查询命令。"""
    return (
        "Get-ChildItem Cert:\\CurrentUser\\My | "
        f"Where-Object {{ $_.Subject -like '*{CODE_SIGN_NAME}*' -and $_.HasPrivateKey }} | "
        "Sort-Object NotAfter -Descending | Select-Object -First 1"
    )


def _run_ps(script: str) -> subprocess.CompletedProcess:
    """在隔离的 PowerShell 进程里执行脚本，返回结果。"""
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def cmd_sign(args: argparse.Namespace) -> int:
    """对 EXE 签名并回读验证。"""
    exe = Path(args.exe).resolve()
    if not exe.exists():
        print(f"[ERROR] 文件不存在: {exe}", file=sys.stderr)
        return 2

    ps = (
        f"$c = {_find_codesign_cert()}; "
        f"if (-not $c) {{ Write-Error 'no cert'; exit 3 }}; "
        f"$r = Set-AuthenticodeSignature -FilePath '{exe}' -Certificate $c; "
        f"Write-Output \"$($r.Status)|$($r.StatusMessage)|$($c.Thumbprint)\""
    )
    r = _run_ps(ps)
    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out:
        print(
            f"[ERROR] 签名失败（是否已运行 install？）:\n{r.stdout}\n{r.stderr}",
            file=sys.stderr,
        )
        return 1

    status, message, thumb = (out.split("|") + ["", "", ""])[:3]
    print(f"[签名] 证书指纹 = {thumb}")
    print(f"[签名] 状态     = {status}")
    print(f"[签名] 说明     = {message}")

    # 回读验证，避免误报成功
    v = verify_signature(exe)
    if v.get("status") == "Valid":
        print(f"[验证] {exe.name}: Valid")
        return 0
    print(f"[验证] {exe.name}: {v.get('status')}", file=sys.stderr)
    return 1


def verify_signature(exe: Path) -> dict:
    """调用 Get-AuthenticodeSignature 读取签名状态与签名者。"""
    ps = (
        f"$s = Get-AuthenticodeSignature -FilePath '{exe}'; "
        'Write-Output "$($s.Status)|$($s.StatusMessage)|'
        '$(if ($s.SignerCertificate) { $s.SignerCertificate.Subject } else { \'\' })"'
    )
    r = _run_ps(ps)
    out = (r.stdout or "").strip()
    if not out:
        return {"status": "Unknown", "message": (r.stderr or "").strip(), "signer": ""}
    status, message, signer = (out.split("|") + ["", "", ""])[:3]
    return {"status": status.strip(), "message": message.strip(), "signer": signer.strip()}


def cmd_verify(args: argparse.Namespace) -> int:
    """仅验证签名状态，供 CI 或构建后自检使用。"""
    exe = Path(args.exe).resolve()
    if not exe.exists():
        print(f"[ERROR] 文件不存在: {exe}", file=sys.stderr)
        return 2
    v = verify_signature(exe)
    print(f"文件   : {exe.name}")
    print(f"状态   : {v['status']}")
    print(f"说明   : {v['message']}")
    print(f"签名者 : {v['signer']}")
    return 0 if v["status"] == "Valid" else 1


def cmd_uninstall(args: argparse.Namespace) -> int:
    """移除已导入的签名证书与根证书信任关系。"""
    cert_dir = Path(args.cert_dir)
    root_cer = cert_dir / ROOT_CER

    ps = (
        f"Get-ChildItem Cert:\\CurrentUser\\My | "
        f"Where-Object {{ $_.Subject -like '*{CODE_SIGN_NAME}*' }} | "
        "ForEach-Object { Remove-Item -Path $_.PSPath -Force; Write-Output $_.Thumbprint }"
    )
    r = _run_ps(ps)
    removed = [l for l in (r.stdout or "").splitlines() if l.strip()]
    print(f"[OK] 已移除个人存储证书 {len(removed)} 张")

    if root_cer.exists():
        r = subprocess.run(
            ["certutil", "-user", "-delstore", "Root", ROOT_CA_NAME],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if r.returncode == 0:
            print("[OK] 已移除根证书信任")
        else:
            print(f"[WARN] 根证书移除失败（可能本就没装）:\n{r.stdout}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器。"""
    p = argparse.ArgumentParser(
        description="自签名代码签名工具链（不依赖 signtool）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--cert-dir",
        default=str(DEFAULT_CERT_DIR),
        help=f"证书存放目录（默认 {DEFAULT_CERT_DIR}）",
    )
    sub = p.add_subparsers(dest="command", required=True)

    g = sub.add_parser("gen-certs", help="生成根 CA 与代码签名证书")
    g.add_argument("--password", help="pfx 密码（不传则交互输入）")
    g.add_argument("--years", type=int, default=3, help="签名证书有效期（年）")
    g.add_argument("--root-years", type=int, default=5, help="根证书有效期（年）")
    g.set_defaults(func=cmd_gen_certs)

    i = sub.add_parser("install", help="装根证书信任 + 导入私钥")
    i.add_argument("--password", help="pfx 密码（不传则交互输入）")
    i.set_defaults(func=cmd_install)

    s = sub.add_parser("sign", help="对 EXE 签名")
    s.add_argument("--exe", required=True, help="待签名 EXE 路径")
    s.set_defaults(func=cmd_sign)

    v = sub.add_parser("verify", help="验证 EXE 签名")
    v.add_argument("--exe", required=True, help="待验证 EXE 路径")
    v.set_defaults(func=cmd_verify)

    u = sub.add_parser("uninstall", help="移除证书与信任关系")
    u.set_defaults(func=cmd_uninstall)

    return p


def main(argv: list[str] | None = None) -> int:
    """命令行入口。"""
    # Windows 控制台默认 GBK，输出中文/符号可能抛 UnicodeEncodeError，
    # 这里统一改成 UTF-8 并对无法编码的字符降级处理，避免半途崩溃。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

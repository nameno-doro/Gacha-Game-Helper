# 代码签名工具链说明

本项目提供一套**纯 Python 实现**的 Authenticode 代码签名方案，
不依赖 Windows SDK / `signtool`，适合本地开发与测试分发。

> ⚠️ **重要前提**：这是**自签名**证书。它的作用域仅限于
> **已手动导入该根证书的机器**。分发给其他人时，对方依然会看到
> “未知发布者”提示 —— 安全性上等同未签名。若要真正消除此提示，
> 必须购买正式的代码签名证书（如 DigiCert / Sectigo）。

---

## 快速开始

```bash
# 1. 生成根 CA + 代码签名证书（会提示设置 pfx 密码）
python tools/code_signing.py gen-certs

# 2. 装根证书信任 + 导入私钥（会提示输入上面设置的密码）
python tools/code_signing.py install

# 3. 给 EXE 签名
python tools/code_signing.py sign --exe E:\gacha_game_helper\Gacha-Game-Helper.exe

# 4. 单独验证签名
python tools/code_signing.py verify --exe <路径>
```

`build_exe.py` 在打包完成后会**自动调用** `sign`。如果证书尚未安装，
构建只会打印警告而不会中断，产物仍可正常使用。

---

## 产物说明

| 文件 | 说明 | 是否入库 |
| --- | --- | --- |
| `tools/signing-certs/root.cer` | 根 CA 公钥证书，用于导入受信任根存储 | ❌ 已忽略 |
| `tools/signing-certs/codesign.pfx` | **含私钥**的签名证书，务必设置强密码 | ❌ 已忽略 |

`.gitignore` 中已配置：

```gitignore
tools/
!tools/code_signing.py
!tools/README-code-signing.md
tools/signing-certs/
*.pfx
*.cer
```

> 🔐 **私钥安全**：`codesign.pfx` 一旦泄露，他人即可冒用你的签名者名称。
> 请与密码分开保管，切勿提交、上传或通过聊天工具明文传输。

---

## 技术要点（踩过的坑）

### 1. 根证书不能带 EKU 限制

`New-SelfSignedCertificate` 生成的根证书默认会附加
`clientAuth` + `serverAuth` 的 EKU。这会导致 Authenticode 链校验失败：

```
The certificate is not valid for the requested usage
```

因此 `gen_certs` 用 `cryptography` 精确构造证书，根 CA **只加**
`BasicConstraints(ca=True, path_length=0)` 和 `KeyUsage(key_cert_sign=True)`，
**不加**任何 `ExtendedKeyUsage`。叶证书则只加 `codeSigning` EKU。

### 2. 根证书必须装入受信任根存储

未导入时签名会失败并报：

```
A certificate chain processed, but terminated in a root certificate
which is not trusted by the trust provider
```

`install` 子命令用 `certutil -user -addstore -f Root` 装入
**当前用户**的受信任根存储，无需管理员权限。

### 3. 签名失败时不会写入任何字节

`Set-AuthenticodeSignature` 在证书链不可信或用途不符时**直接报错、
不写入签名**。所以「脚本没报错」不代表签名成功 —— 必须回读验证。
本工具的 `sign` 子命令会在写入后立刻调用 `verify` 复查。

### 4. 校验签名要用对 PE 字段

`pefile` 不会为 `IMAGE_DIRECTORY_ENTRY_SECURITY` 生成
`DIRECTORY_ENTRY_SECURITY` 属性 —— 因为该目录存的是**文件偏移**
而非 RVA。正确做法是直接读 `OPTIONAL_HEADER.DATA_DIRECTORY[idx]`。
`Size == 0` 即表示未签名。

### 5. Windows 控制台编码

控制台默认 GBK，输出 `✅` 等符号会抛 `UnicodeEncodeError`。
`main()` 里统一把 stdout/stderr `reconfigure` 成 UTF-8 并
`errors="replace"`，避免脚本跑到一半崩掉。

---

## 常见问题

**Q：`install` 报 `UI is not allowed in this operation`？**
A：`Import-Certificate` 在部分环境会触发 UI 限制，改用 `certutil -addstore`
（本工具已采用后者）。

**Q：签名后仍是「未知发布者」？**
A：说明当前机器未导入根证书，或导入位置不是**当前用户**的受信任根。
重新运行 `install`。

**Q：如何撤销全部信任？**
A：`python tools/code_signing.py uninstall`，会移除个人存储中的签名证书
和根证书信任关系。

**Q：能给 `.ps1` / `.bat` 签名吗？**
A：`.ps1` 支持 Authenticode，把 `--exe` 换成对应文件即可
（`Set-AuthenticodeSignature` 本身支持）。`.bat` 不支持 Authenticode 签名。

---

## 迁移到正式证书

拿到正式代码签名证书（`.pfx`）后：

1. 把 `.pfx` 放到项目外（切勿入库）；
2. 用证书的实际 Subject 替换 `code_signing.py` 中的 `CODE_SIGN_NAME`；
3. 不需要再 `install` 根证书（正式证书由系统内置 CA 背书）；
4. `sign` 子命令逻辑不变。

若需时间戳（推荐，可让签名在证书过期后依然有效），
可在 `sign` 中给 `Set-AuthenticodeSignature` 加 `-TimestampServer` 参数：

```powershell
Set-AuthenticodeSignature -FilePath ... -Certificate $c `
  -TimestampServer "http://timestamp.digicert.com"
```

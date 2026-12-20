# 上传到 GitHub · 操作指南

本仓库已由 WorkBuddy 完成本地整理与提交，你只需做「建仓库 + 推送」两步。

## 一、推送脚本（推荐，最省事）

仓库根目录的 `一键推送.command` 已配置好（`SFYanming / zhanshiliejin-system`）。

1. 先在 GitHub 网页新建仓库（见下方「二、新建仓库」）。
2. 双击 `一键推送.command`（若打不开：终端里 `chmod +x 一键推送.command` 后再双击）。
3. 提示时粘贴你的 GitHub Token（ghp_ 开头），**输入时不显示字符是正常的**。
4. 回车完成推送。

> Token 只用于本次推送，不保存到任何文件、不显示在屏幕上。用后建议去 GitHub → Settings → Tokens 确认其权限范围。

## 二、新建仓库（首次必做）

1. 打开 https://github.com/new
2. Repository name 填：`zhanshiliejin-system`
3. 选 **Public**（公开仓库）
4. **不要**勾选 "Add a README / .gitignore / license"（本地已备好，勾了会冲突）
5. 点 Create repository

然后运行上面的推送脚本即可。

## 三、命令行手动推送（可选）

```bash
cd <本仓库目录>
git remote -v                       # 确认 origin 指向 SFYanming/zhanshiliejin-system
git push -u origin main             # 首次推送；会提示输入用户名与 Token
# 用户名填 SFYanming，密码栏粘贴 Token（不是 GitHub 登录密码）
```

## 四、日常更新代码

改完代码后在仓库目录运行 `一键推送.command`，脚本会自动提交改动再推送，无需重复建仓库。

## 五、安全须知

- **公开仓库 = 源码对所有人可见**：本仓库已做脱敏，不含任何服务器密码、公网 IP、API Key。
- 今后新增文件前，确认不要写入真实密钥、密码、服务器 IP；密钥一律走环境变量 + `.gitignore` 排除。
- 若 Token 曾在截图或聊天中明文出现，立即去 https://github.com/settings/tokens 撤销并重建。

## 六、验证是否推送成功

```bash
git ls-files | grep -E "mirror.env|\.bak|__pycache__|log.txt"   # 应为空（无敏感/运行文件入库）
grep -c 'ghp_' .git/config                                      # 应为 0（无 token 残留）
git config branch.main.remote                                   # 应为 origin
```

# shanbay-auto

扇贝单词每日自动刷词脚本。纯 API 调用，无需浏览器操作，1 秒完成每日背词任务。

## 原理

通过 Chrome DevTools Protocol (CDP) 直接从运行中的浏览器进程读取已登录的扇贝 cookie，调用扇贝内部 API 将当日全部词条标记为"认识"，跳过浏览器渲染和 UI 交互。

> **为什么用 CDP？** 新版 Edge 更改了 cookie 加密格式（32 字节裸 AES 密钥），传统解密方式（如 rookiepy）已失效。本方案使用 CDP 完全绕过解密，直接从浏览器内存获取 cookie。

## 特性

- **纯 API 调用**，不渲染页面、不模拟点击，1 秒完成
- **CDP 提取 cookie**，绕过 Edge 新版加密，无需手动复制
- **支持 Edge 和 Chrome**，安装时自由选择
- **浏览器自动启动**，未运行时自动拉起并附加调试端口
- **自动重试**，网络请求失败时指数退避重试 3 次
- **学习时间随机化**，每词 3-8 秒随机，降低风控风险
- **日志按天轮转**，自动保留最近 7 天，不会破坏正在写入的日志
- **日志脱敏**，自动屏蔽 cookie、token 等敏感信息
- **每日去重**，同一天只执行一次，失败可重试
- **双重触发**，登录后 45 秒和每天 12:00 各检查一次，长期不注销也会运行
- **并发保护**，计划任务互斥 + 本地文件锁，手动双击也不会重复跑
- **失败重试**，脚本异常退出时计划任务自动重试 2 次

## 快速开始（推荐）

1. 安装 [Python 3.8+](https://www.python.org)，安装时勾选 **Add python.exe to PATH**
2. 在浏览器中登录 [web.shanbay.com](https://web.shanbay.com)
3. 双击 `install.bat`

`install.bat` 会引导你完成以下步骤：

```
============================================
  shanbay-auto installer
============================================

[1/4] Checking Python...
[2/4] Installing dependencies...
[3/4] Choose browser...

  1) Edge  (default)
  2) Chrome

Select browser [1/2] (default 1):
[4/4] Creating scheduled task...
```

安装完成后，计划任务会在登录后延迟 45 秒、以及每天 12:00 各触发一次，同一天只跑一次。
这样即使电脑长期不注销，也能每天自动检查任务。

> **提示**：浏览器选择会保存到 `.shanbay_config.json`，之后自动读取。如需更换浏览器，重新运行 `install.bat` 即可。

如需修改每日触发时间：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File install_task.ps1 -DailyTime "09:30"
```

- 手动跑一次：双击 `run.bat`
- 运行日志：`shanbay.log`
- 移除自启：双击 `uninstall.bat`

## 手动方式

```bash
pip install -r requirements.txt
python shanbay.py
```

常用参数：

```bash
python shanbay.py --force      # 忽略今日完成状态，强制执行一次
python shanbay.py --dry-run    # 只读取状态和待学词条，不提交、不更新状态
```

输出示例：

```
[*] 扇贝单词自动刷词 v4 (CDP+API) - Edge
[*] 浏览器未运行，正在启动 Edge 并附加调试端口...
[+] Edge 调试端口就绪
[+] Cookie 有效
[*] 今日任务：40 新词 + 0 复习
[+] 完成！40 新词 + 0 复习，全部标记为认识
```

## 配置

### 浏览器选择

通过以下方式指定浏览器（优先级从高到低）：

1. **环境变量** `SHANBAY_BROWSER`（值为 `edge` 或 `chrome`）
2. **配置文件** `.shanbay_config.json`（`install.bat` 自动生成）
3. **默认** Edge

### 高级环境变量

| 变量 | 说明 |
| --- | --- |
| `SHANBAY_BROWSER_PATH` | 自定义浏览器可执行文件路径，优先级最高 |
| `SHANBAY_EDGE_PATH` / `SHANBAY_CHROME_PATH` | 分别指定 Edge / Chrome 路径（兼容旧配置） |
| `SHANBAY_EDGE_USER_DATA_DIR` | Edge 独立用户数据目录 |
| `SHANBAY_EDGE_DISK_CACHE_DIR` | Edge 独立缓存目录 |
| `SHANBAY_CHROME_USER_DATA_DIR` | Chrome 独立用户数据目录 |
| `SHANBAY_CHROME_DISK_CACHE_DIR` | Chrome 独立缓存目录 |

设置独立用户数据目录后，可以在浏览器已打开的情况下启动一个带调试端口的独立实例；
首次使用该目录时需要登录一次扇贝。

## 注意事项

- 支持 Windows 10/11 + Edge 或 Chrome（CDP 需连接运行中的浏览器进程）
- 浏览器未运行时脚本会自动启动，但需在浏览器中保持扇贝登录态
- 如果浏览器已普通启动且没有开放调试端口，新进程无法补开端口；脚本会提示你完全退出浏览器后重试，或使用上面的独立用户数据目录
- 浏览器中扇贝登录态过期后需重新登录一次
- 所有词条标记为"认识"，适合刷量/打卡场景，不适合真正背词
- 脚本会通过 CDP 开启浏览器远程调试端口（固定绑定 `127.0.0.1:9222`），仅用于本地提取 cookie
- `.shanbay_config.json`、`.shanbay_state.json`、`.shanbay.lock` 和 `shanbay.log*` 已加入 `.gitignore`，不要提交到仓库
- 请自行评估使用风险

## License

MIT

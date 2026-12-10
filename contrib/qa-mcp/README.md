# DOSBox-X QA MCP for Windows x64

本目录提供本地 stdio MCP 服务。宿主启动同目录的 `dosbox-x.exe`，通过该模拟器原有的 loopback 调试通道收集画面、发送客体输入、记录时间线并读取断点现场。DOSBox-X 源码基线为 `05b0cfa68f9a`。

## 使用构建产物

在 MCP 客户端中，将服务的 command 指向 `dosbox-qa-mcp.exe`，参数传入 `--profile` 和一个本地 profile 的绝对路径。可选的 `--runs` 指定证据及快照目录，默认位置为当前用户的 `%LOCALAPPDATA%\DOSBox-X-QA`。示例客户端配置字段如下。

```json
{
  "mcpServers": {
    "dosbox-qa": {
      "command": "C:\\code\\dosbox-x\\bin\\x64\\Release SDL2\\dosbox-qa-mcp.exe",
      "args": ["--profile", "D:\\DOSBoxProfiles\\my-game", "--runs", "D:\\DOSBoxRuns"]
    }
  }
}
```

每个 profile 包含一份由操作者提供的 `dosbox.conf` 及一个 `guest` 目录。PC-98 示例读取 `guest/game.hdi`。IBM DOS 示例将 `guest` 挂为 C 盘，启动到 DOS 提示符。需要自动进入游戏时，可在 profile 的 `[autoexec]` 末尾写入游戏自带的启动命令。示例与本构建都不捆绑游戏镜像。

`qa_start` 复制 profile 后启动实例。用于写入的全部磁盘镜像、目录盘、配置和存档应放在 profile 的 `guest` 下，挂载使用相对路径。配置中指向实例外的绝对挂载不属于快照范围。一个 MCP 服务拥有一个实例，另一个服务可使用独立的运行目录并行工作。

## 工具

| 工具 | 行为 |
| --- | --- |
| `qa_start`、`qa_close`、`qa_status` | 建立或关闭本次实例，读取机型、暂停状态、原始分辨率及帧号。启动命令只接受预配置的 profile。 |
| `qa_screenshot` | 返回最新一个完整渲染帧的 PNG、帧号和文件位置。保存原始渲染尺寸及有效调色板，键鼠坐标与 PNG 对齐。 |
| `qa_keys`、`qa_press`、`qa_click` | 查看构建所用键名，按帧按下及释放按键，或在客体窗口像素坐标点击。 |
| `qa_timeline`、`qa_replay` | 提交或重放 `key/button/move/relative/mark` 序列。相同帧偏移保持提交顺序，完成时返回各事件的实际帧号。 |
| `qa_wait` | 等待下一个完整渲染帧或调试器实际暂停，返回命中或超时状态。 |
| `qa_execution`、`qa_breakpoint`、`qa_read_memory` | 暂停、恢复、读取 CPU、单步、列举或设置执行断点。内存读取沿用当前构建的 `MEMREAD`，每次 1–256 字节，限实模式常规内存。 |
| `qa_save`、`qa_load` | 将模拟器状态槽与隔离 `guest` 内容存入一个带哈希的检查点，恢复时重启本次实例、核对挂载与媒体，再载入客体状态。 |

时间线的 `at=0` 表示接收请求后的第一个完整渲染帧。按键和按钮可以跨多个帧保持，到序列结尾释放。相对鼠标事件的每轴范围为 −127 至 127。直接读取 PC-98 总线鼠标计数器的游戏优先使用相对移动，绝对点击依赖游戏与 DOS 鼠标驱动使用一致的坐标状态。

录像证据是 `timelines/<trace>.json` 中的客体操作与实际帧号。跨会话重放须从等价起点开始，服务会核对模拟器、配置和初始媒体的哈希。机器检查点绑定原运行目录的绝对挂载路径。冷恢复若遇到挂载不匹配或启动过程改写了检查点媒体，会保留错误并停止该次恢复。仅有工具应答不能证明某条剧情分支已到达。

## 构建

本次构建使用 Visual Studio 2022、MSVC v143、Windows SDK 10.0.26100.0 和 Python 3.11。向专用 Python 环境安装 `requirements-build.txt` 后执行：

```powershell
.\contrib\qa-mcp\build.ps1 -Python 'D:\build-cache\dosbox-qa\venv\Scripts\python.exe'
```

产物在 `bin/x64/Release SDL2`。键码表从当前源码的 `include/keyboard.h` 生成并打入 MCP 可执行文件。此构建脚本只进行编译、链接与打包。

按帧排程、保持与释放键鼠、从共同基线重放的实现参考 md0-code/dosbox-x-mcp 的 companion v2（`db015c61325ab18dda500b5ae956ee3622f0f7b3`）。本移植使用本地 DOSBox-X 现有 TCP 调试协议的 `EXEC QA` 扩展。上游的 v2 命名管道客户端使用不同的协议。许可见同目录的 `UPSTREAM-LICENSE.txt`。

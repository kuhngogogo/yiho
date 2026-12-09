# 衣候·YIHO 安装与使用

欢迎使用衣候·YIHO。

本教程将带你从安装应用开始，逐步生成自己的天气与穿搭墨卡，并将它显示在 NOTE4 上。

你可以先完成离线预览，看看衣候的实际显示效果。这一步不需要申请 API 凭据，也不需要连接设备。

确认效果后，再继续配置真实天气、极趣云及后台自动更新。

本教程适用于衣候 v0.2.0。当前已验证 Ubuntu x86_64、Python 3.12 与 ZECTRIX NOTE4 黑白版固件 3.7.9。

以下命令在运行衣候的 Ubuntu 终端执行。每段代码按顺序运行。`yihou_python`、`yihou_config` 和 `yihou_preview` 只在当前 Shell 会话中有效。换一个终端时，从所需章节的变量赋值重新开始。安装、复制模板和安装 service 时须进入源码根目录。

## 1. 安装衣候

正式版本发布后，从 GitHub 获取对应源码。若已解压源码，安装系统依赖后进入源码根目录，跳过 `git clone` 和 `cd yiho` 两行。

```bash
sudo apt install git python3.12 python3.12-venv fonts-noto-cjk openssl
git clone --branch v0.2.0 --depth 1 https://github.com/kuhngogogo/yiho.git
cd yiho
install -d -m 0700 "$HOME/.local/opt/yihou-weather-cloud"
python3.12 -m venv "$HOME/.local/opt/yihou-weather-cloud/venv"
yihou_python="$HOME/.local/opt/yihou-weather-cloud/venv/bin/python"
"$yihou_python" -m pip install -r requirements.lock
"$yihou_python" -m pip install --no-build-isolation --no-deps .
"$yihou_python" -m pip check
"$yihou_python" -B -m yihou_weather --help
```

`fonts-noto-cjk` 提供渲染所需的 Noto Sans CJK SC 常规与粗体。请先安装该系统字体包，缺少字体时无法出图。先安装 `requirements.lock`，以便在虚拟环境中备齐 setuptools 和运行依赖，再安装项目源码。首次安装依赖通常需要访问包索引。发行包名为 `yiho`，运行入口为 `python -m yihou_weather`。

`pip check` 显示 `No broken requirements found.`，且帮助列出 `once`、`serve` 和 `status`，即完成安装。

## 2. 生成离线预览

离线预览使用合成天气数据，生成一张 400×300、1-bit PNG。此步骤无需 API 账号或 NOTE4，全程在本地运行。

```bash
yihou_python="$HOME/.local/opt/yihou-weather-cloud/venv/bin/python"
yihou_preview=$(mktemp -d /tmp/yihou-preview.XXXXXXXX)
"$yihou_python" -B -m yihou_weather once --offline --state-dir "$yihou_preview"
"$yihou_python" -B -m yihou_weather status --state-dir "$yihou_preview"
printf '%s\n' "$yihou_preview/latest.png"
```

离线模式不发送真实网络请求，也不向设备推送。`--state-dir` 要使用 `/tmp` 下的专用子目录。用图像查看器打开最后输出路径中的 `latest.png`。能看到今日穿搭和六日天气，即预览成功。重新打开终端时，可在图像查看器中直接打开之前打印的路径。

## 3. 配置真实天气

天气数据由和风天气 QWeather 提供。请自行申请 API 凭据，遵守账户适用的服务条款。当前 NOTE4 画面的归因限制见项目第三方声明。 [和风天气归因要求](https://dev.qweather.com/docs/terms/attribution/) · [服务条款](https://dev.qweather.com/docs/terms/tos/) · [第三方声明](../THIRD_PARTY_NOTICES.md)

从源码根目录复制模板，并在本机生成 Ed25519 密钥。已有配置和私钥会保留，公钥从当前私钥导出。

```bash
umask 077
yihou_config="$HOME/.config/yihou-weather-cloud"
install -d -m 0700 "$yihou_config"
if [ ! -e "$yihou_config/config.toml" ]; then
  install -m 0600 deploy/cloud/config.toml.example "$yihou_config/config.toml"
fi
if [ ! -e "$yihou_config/qweather-ed25519-private.pem" ]; then
  openssl genpkey -algorithm ED25519 -out "$yihou_config/qweather-ed25519-private.pem"
fi
openssl pkey -pubout -in "$yihou_config/qweather-ed25519-private.pem" \
  -out "$yihou_config/qweather-ed25519-public.pem"
```

在和风天气控制台创建项目，只上传 `qweather-ed25519-public.pem` 来建立 JWT 凭据。将 `qweather-ed25519-private.pem` 保存在本机，保持权限为 `0600`，不要上传、分享或提交到 Git。用本地编辑器打开 `~/.config/yihou-weather-cloud/config.toml`，填入账户对应的值。 [和风天气控制台](https://console.qweather.com/) · [项目与凭据](https://dev.qweather.com/docs/configuration/project-and-key/) · [身份认证](https://dev.qweather.com/docs/configuration/authentication/)

| 字段 | 填写内容 |
| --- | --- |
| `api_host` | 控制台分配的专属 API Host，仅写主机名。 |
| `developer_id` | 控制台设置中的开发者 ID。 |
| `project_id`、`credential_id` | 项目 ID 和 JWT 凭据 ID。 |
| `private_key_path` | 本机私钥的绝对路径。 |
| `city` | 中国城市名称，模板默认为杭州。 |
| `timezone`、`forecast_refresh_hours` | 保留根级配置 `Asia/Shanghai` 和整数 `3`。 |
| `cloud.enabled` | 首次验证真实天气时保持 `false`。 |

用量、免费额度及费用以账户的官方当期条款和价格为准。 [和风天气定价](https://dev.qweather.com/docs/finance/pricing/)

首次运行前先停止正在运行的衣候实例。运行以下命令请求真实天气并生成本地图。这一轮先保持 Cloud 关闭。

```bash
yihou_python="$HOME/.local/opt/yihou-weather-cloud/venv/bin/python"
"$yihou_python" -B -m yihou_weather once --live
"$yihou_python" -B -m yihou_weather status
```

首次成功请求后，`status` 中应有 `last_weather` 和 `last_png` 的时间，`weather_error` 和 `render_error` 为 `null`。打开 `~/.local/state/yihou-weather-cloud/latest.png`，查看所选城市及日期是否符合预期。

## 4. 配置 NOTE4 与极趣云

在「极趣空间」小程序绑定自己的黑白 NOTE4。扫码登录极趣云，打开「开放 API」创建自己的 API Key，再从设备列表获取目标 `device_id`。确认一个可覆盖的原厂墨卡位置，并保留其原内容和设置以便恢复。同一个位置只让一个应用更新。请同时核对账户适用的开放 API 条款和额度。 [设备帮助](https://wiki.zectrix.com/zh/home) · [极趣云](https://cloud.zectrix.com/) · [API 文档](https://wiki.zectrix.com/zh/software/api-docs)

通过本地私有编辑器将 Key 单独写入 `~/.config/yihou-weather-cloud/zectrix.key` 的一行，设为 `0600`。不要把 Key 放进命令行、公开源码、日志或示例配置。

在 `config.toml` 的 `[cloud]` 中填写 `device_id`、整数 `page_id`（1–5）以及 `api_key_file` 的绝对路径。确认目标设备和位置后设置 `enabled = true`。停止其他衣候实例后，执行一次推送。

```bash
yihou_python="$HOME/.local/opt/yihou-weather-cloud/venv/bin/python"
"$yihou_python" -B -m yihou_weather once --live --push
"$yihou_python" -B -m yihou_weather status
```

`cloud_accepted` 表示极趣云已接收请求。等待设备按自身周期同步，再在指定墨卡位置目视确认画面。

## 5. 设置持续运行与后台更新

**前台运行。** 在终端启动，按 Ctrl+C 停止。默认持续更新本地图片。要向已确认的墨卡持续推送，可在命令末尾添加 `--push`，并保持配置中的 `cloud.enabled = true`。

```bash
yihou_python="$HOME/.local/opt/yihou-weather-cloud/venv/bin/python"
"$yihou_python" -B -m yihou_weather serve --live
```

**后台运行。** 停止前台实例。从源码根目录安装 Ubuntu 用户级 systemd 服务。提供的服务默认只更新本地图片。

```bash
install -d "$HOME/.config/systemd/user"
install -m 0644 deploy/cloud/yihou-weather-cloud.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now yihou-weather-cloud.service
systemctl --user status yihou-weather-cloud.service
```

完成首次推送并确认目标位置后，可用 `systemctl --user edit yihou-weather-cloud.service` 添加下面的设置，再运行 `systemctl --user restart yihou-weather-cloud.service` 开启后台推送。

```ini
[Service]
ExecStart=
ExecStart=%h/.local/opt/yihou-weather-cloud/venv/bin/python -B -m yihou_weather serve --live --push
```

定时刷新按北京时间三小时时隙安排，设备另按自己的周期取回画面。退出登录后能否继续运行取决于用户级 systemd 管理器是否继续运行。需无人登录时持续运行，请先确认系统支持保留该用户的服务，并请有系统管理权限的管理员核对和配置。自然时隙自动上屏及长期运行稳定性仍在观察。

## 6. 停止应用与排查问题

前台运行按 Ctrl+C。后台只停止当前运行可使用 `systemctl --user stop yihou-weather-cloud.service`。要同时取消随用户管理器启动，运行：

```bash
systemctl --user disable --now yihou-weather-cloud.service
```

| 情况 | 排查方法 |
| --- | --- |
| 不能出图或中文显示异常 | 确认已安装 `fonts-noto-cjk`，并使用衣候虚拟环境中的 Python。 |
| 配置或认证失败 | 检查专属主机名、三个 ID、路径和文件权限。JWT 认证还依赖正确的系统时钟。和风天气与极趣云使用各自的账户凭据。 |
| 极趣云已接收，设备未显示 | 检查设备是否在线、同步周期及目标墨卡位置。确认同一位置只有一个更新者。 |
| Cloud 状态为 `outcome_unknown` | 先停止自动推送，核对设备和极趣云中的目标状态，再决定是否允许重试。保留推送账本和天气缓存供排查。 |

用 `journalctl --user -u yihou-weather-cloud.service -n 30` 查看用户级后台日志。对外求助前，移除凭据、设备标识、墨卡标识、个人配置和本机路径。

## 7. 开发及离线回归测试

Ubuntu 可用 `sudo apt install python3-jsonschema python3-pyrsistent python3-attr` 安装测试依赖。然后进入源码根目录。

```bash
yihou_python="$HOME/.local/opt/yihou-weather-cloud/venv/bin/python"
PYTHONPATH="src:tests:/usr/lib/python3/dist-packages" \
  "$yihou_python" -B -m unittest discover -s tests -v
```

离线回归以替身处理 HTTP 请求。运行环境依赖见 `requirements.lock`，测试版本见 `requirements-test.lock`。维护衣物 SVG 时，可在有 Cairo 的 Ubuntu 上用 `"$yihou_python" -B tools/convert_garment_icon.py <SVG文件> <36或40或56或64> <新PNG路径>` 输出到临时目录。正式资产尺寸与摘要以资产 Manifest 为准。

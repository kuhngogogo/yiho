# 衣候·YIHO 第三方许可与数据来源

MIT 许可覆盖 Kuhn 有权授权的项目自身代码及相应原创资产。第三方组件继续适用各自许可证。下列依赖由使用者安装。源码发行范围仅包含项目文件与合成示例。

## Python

| 用途 | 安装包与许可证 |
| --- | --- |
| 直接依赖 | Requests 2.34.2，Apache-2.0。urllib3 2.8.0，MIT。PyJWT 2.15.1，MIT，使用 crypto extra。Pillow 13.0.0，MIT-CMU。 |
| 运行传递依赖 | certifi 2026.11.20，MPL-2.0。charset-normalizer 3.5.3，MIT。idna 3.20，BSD-3-Clause。cryptography 50.0.2，Apache-2.0 OR BSD-3-Clause。cffi 2.1.1，MIT-0。pycparser 3.12，BSD-3-Clause。 |
| 构建 | setuptools 84.2.1，MIT。 |
| 仅测试，Ubuntu 系统包 | attrs 23.2.0，MIT。jsonschema 4.10.3，MIT。pyrsistent 0.20.0，MIT，Ubuntu 包内的 _toolz.py 为 BSD-3-Clause。 |

许可证来自锁定安装分发的元数据及许可证文件。Pillow 等上游 wheel 可能自带原生依赖，项目仅声明安装要求。如果未来直接再分发 wheel、系统字体或其附带组件，应保留相关许可证及上游 NOTICE，并复核所选构件的义务。 [Pillow 许可证](https://github.com/python-pillow/Pillow/blob/main/LICENSE) · [Requests 许可证](https://github.com/psf/requests/blob/main/LICENSE) · [cryptography 源码](https://github.com/pyca/cryptography)

## 字体、图标和开发工具

- 使用 Ubuntu `fonts-noto-cjk` 提供的 Noto Sans CJK SC 常规及粗体字体，字体为 SIL Open Font License 1.1。发行目录不含字体文件。 [Noto Sans CJK 许可证](https://github.com/notofonts/noto-cjk/blob/main/Sans/LICENSE)
- 天气符号由 Renderer 的绘图指令生成，源码未见打包的第三方天气图标。天气响应里的现象或枚举用于选择画法。
- 衣物的 SVG 和四档 PNG 使用项目许可，范围见[资产来源](ASSET_PROVENANCE.md)。
- 可选 SVG 转换工具调用系统 libcairo，运行应用无需该工具。Cairo 由系统提供。 [Cairo 许可](https://www.cairographics.org/)

## 数据与设备

- 天气数据由和风天气 QWeather 提供。其归因条款要求在数据展示视图中呈现来源名称及响应中的完整归因（如有）。当前 NOTE4 页面未完整呈现这些信息，文档中的来源声明不构成供应商授予的特殊设备豁免。用户须自行申请凭据并遵守账户适用的条款。项目示例使用合成天气。 [注明来源](https://dev.qweather.com/docs/terms/attribution/) · [服务条款](https://dev.qweather.com/docs/terms/tos/) · [缓存限制](https://dev.qweather.com/docs/best-practices/cache/)
- 极趣云 API 用于向用户自己的 NOTE4 指定位置交付画面。设备名称和型号用于说明兼容性。用户须自行申请极趣云 API Key，并遵守账户适用的条款。 [极趣云 API 文档](https://wiki.zectrix.com/zh/software/api-docs) · [开源范围](https://wiki.zectrix.com/zh/software/opensource) · [官网使用条款](https://www.zectrix.com/terms.html)

# 衣候·YIHO

**让每天的穿衣，恰如其候。**

为电子墨水屏而设计的天气与穿衣建议应用。

首发适配 ZECTRIX NOTE4 黑白版。

<p align="center">
  <a href="docs/showcase/README.md"><img src="docs/showcase/01-brand.jpg" alt="衣候·YIHO 品牌海报：让每天的穿衣，恰如其候" width="400"></a>
</p>

[安装教程](docs/install.md) · [产品展示](docs/showcase/README.md) · [v0.2.0 Release](https://github.com/kuhngogogo/yiho/releases/tag/v0.2.0)

## 关于衣候

天气预报告诉我们今天有多冷、是否下雨，却往往还需要自己判断：该穿哪件衣服，要不要多带一件外套，出门是否需要带伞。

衣候希望让这件小事变得简单一点。

它结合气温、温差与风雨信息，将天气转化为具体的衣物搭配建议，并以一张简洁的黑白墨卡呈现。

除了今天和未来的天气，衣候还特意保留了过去两天的天气信息。因为冷暖不仅是一个数字，也是我们刚刚经历过的生活。参考前两天的气温与自己的穿衣体验，今天该多穿一点，还是少穿一点，也就有了更直观的依据。

每天出门前，看一眼就好。

![衣候·YIHO](docs/preview.png)

*400×300 黑白墨卡 · 正式 Renderer 合成天气示例 · 非实机照片*

## 功能特点

### 今日穿搭

基于 12 件日常衣物及雨具组成的衣物知识库，结合气温、温差及可用的风雨信息，生成当日穿搭建议。

### 有参照的六日天气

过去两天、今天、未来三天。

不同于侧重展示未来天气的常规预报，衣候特意保留过去两天的天气信息，让用户能够结合近期的冷暖感受与穿衣体验，更直观地判断今天应该怎么穿，同时提前了解未来的天气变化。

### 为墨水屏而设计

从信息布局、衣物图标到黑白渲染，针对 NOTE4 的 400×300 屏幕进行设计，兼顾信息表达、视觉质感与小尺寸屏幕的辨识度。

### 无需刷机

通过极趣 Cloud API 更新指定原厂墨卡，与设备原有功能及使用其他墨卡位置的应用共存。

### 开源，自主部署

使用 Python 轻量运行，可部署在符合运行条件的个人电脑或家庭服务器上，无需依赖衣候提供的托管服务。

## 设计与理念

<p>
  <a href="docs/showcase/README.md#yiho--02"><img src="docs/showcase/02-value.jpg" alt="YIHO 02：让天气预报，多一个答案" width="108"></a>
  <a href="docs/showcase/README.md#yiho--03"><img src="docs/showcase/03-design.jpg" alt="YIHO 03：方寸之间，自有考量" width="108"></a>
  <a href="docs/showcase/README.md#yiho--04"><img src="docs/showcase/04-lifestyle.jpg" alt="YIHO 04：每天出门前，看一眼就好" width="108"></a>
</p>

[查看四张完整海报](docs/showcase/README.md) · 海报中的设备、生活场景及天气为合成示例。

## 开始使用

目前已验证的运行环境：

- ZECTRIX NOTE4 黑白版
- 设备固件 3.7.9
- Ubuntu x86_64
- Python 3.12

使用流程：

1. 安装衣候并生成离线预览。
2. 配置自己的和风天气 API 凭据。
3. 配置极趣 Cloud API 与目标墨卡。
4. 启动应用，设置后台自动更新。

离线预览不需要任何 API 账号，也不需要连接 NOTE4。

**[查看完整安装与使用教程](docs/install.md)**

## 工作原理

天气数据 → 天气需求分析 → 衣物组合推荐 → 黑白画面渲染 → 极趣 Cloud API → NOTE4

衣候通过和风天气获取天气信息，由规则化推荐引擎生成穿搭建议，使用 Pillow 渲染严格 1-bit 黑白画面，再通过极趣云更新指定墨卡。

推荐引擎为今天及未来三天分别计算穿搭建议，当前墨卡呈现今日完整穿搭及六日天气。过去两天的天气用于提供近期冷暖参照，帮助用户结合自己的穿衣体验进行判断。

天气按北京时间每三小时安排刷新，实际设备显示时间取决于设备同步周期。

关于衣物知识库与组合规则，参见 [Garment System](docs/garment-system.md)。

## 已知限制

- 当前适配 NOTE4 黑白版，其他设备尚未验证。
- 当前支持中国城市级天气查询。
- 穿搭建议面向普通城市日常生活，不作为专业户外或极端天气防护指南。
- 遇到天气数据缺测时，墨卡可能显示延迟或缺项提示。
- 自然时隙自动上屏及长期运行稳定性仍在观察。
- macOS、Windows 及其他 Linux、NAS 环境尚未完成兼容性验证。

## 数据来源与许可证

天气数据由 [和风天气 QWeather](https://www.qweather.com/) 提供，设备推送使用 [ZECTRIX Cloud API](https://wiki.zectrix.com/zh/software/api-docs)。

使用者需自行申请相应 API 凭据并遵守适用的服务条款。当前设备画面未完整满足和风天气的视图内归因要求，详见第三方声明。

衣候由 Kuhn 发起、设计决策并维护，使用 AI 工具辅助设计、开发及部分视觉资产创作。

项目有权授权的代码及相应原创资产采用 MIT 许可证。第三方依赖、字体及在线服务适用各自的许可证或服务条款。

[MIT License](LICENSE) · [第三方声明](THIRD_PARTY_NOTICES.md) · [资产来源](ASSET_PROVENANCE.md)

---

因候而衣。

衣候·YIHO

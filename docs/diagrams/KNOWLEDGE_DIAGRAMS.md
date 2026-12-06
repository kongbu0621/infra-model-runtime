# 知识库协作图源与生成

[协作图与职责说明](../ARCHITECTURE_MAPS.md#repositories) · [高清原图（点击放大）](https://github.com/kongbu0621/infra-model-runtime/raw/5e9a05d62b1a11f276df93ac182231a439b26557/docs/diagrams/knowledge-repositories.png) · [SVG](knowledge-repositories.svg) · [Mermaid 源码](knowledge-repositories.mmd)

本图含 7 个 Public 组件与 2 个 Private 仓库，共 9 个节点、4 个职责区域、14 条连线。两个私有仓库的名称与职责经所有者确认公开，仓库内容仍由各自权限保护；公共组件可由不同应用复用。实线表示已有接口或机制，虚线按标注表示计划接入或按需组合；不表示全部实现、安装或部署完成。

固定深色背景 `#181a1b`、深蓝节点 `#162b40`、浅蓝文字 `#98c8ff` 与细灰连线 `#777e87`。SVG 使用固有宽高及原生文字；PNG 以两倍比例导出，尺寸为 3124 × 4054 像素。点击图或高清链接直接打开固定提交的 PNG 原始地址，浏览器可切换适合窗口和原始尺寸并滚动查看；使用原图域名，避免 GitHub 同仓页面导航拦截 `?raw=true`。

编辑唯一 `.mmd` 图源后，将 SVG 和 PNG 一起生成并提交。使用已有 Mermaid CLI 12.2.0 / Mermaid 12.3.0、Firefox 与 Noto Sans CJK SC 字体；不同版本或字体可能改变布局。保留 `htmlLabels: false` 和 `flowchart.useMaxWidth: false`。

```sh
mmdc -i docs/diagrams/knowledge-repositories.mmd -o docs/diagrams/knowledge-repositories.svg -b '#181a1b' -I knowledge-repositories
mmdc -i docs/diagrams/knowledge-repositories.mmd -o docs/diagrams/knowledge-repositories.png -b '#181a1b' -I knowledge-repositories -s 2
```

自定义浏览器配置用 `--puppeteerConfigFile`。提交前核对节点、连线、职责与状态，检查中文、边框和连线标签，以及图片链接和实际放大效果；图示验证不替代组件实现验收。

各相关仓库分别保存共享 Mermaid 图源、SVG、PNG 和说明。文档链接使用本仓相对路径，放大链接固定到本仓保存该图片的提交。职责或连线变化时同步图源、两种图片、职责表与链接，并核对共享文件摘要，避免不同仓库出现互相矛盾的版本。


## 技术应用主图与交付存储补图

[六项技术怎样用于九个仓库](../TECHNICAL_ROADMAP.md) · [技术应用高清图](https://github.com/kongbu0621/infra-model-runtime/raw/5e9a05d62b1a11f276df93ac182231a439b26557/docs/diagrams/knowledge-technical-roadmap.png) · [主图 SVG](knowledge-technical-roadmap.svg) · [主图 Mermaid](knowledge-technical-roadmap.mmd)

主图 `knowledge-technical-roadmap.mmd` 以六项技术为中心，每项技术单独连到参与的仓库。共有 **6 个技术节点、30 个仓库用途节点、1 个图例节点、30 条有文字的可见连线**，覆盖 **9 个不同仓库**；相同仓库按技术组重复显示，不代表新增组件或数据库。实线表示设计中的实现、应用或消费职责，虚线表示支撑、材料或按需关系；两者都不表示已经完成集成，也不是安装依赖。组间不可见连线仅控制排版。

主图沿用固定深色和蓝色风格；技术主节点使用 `#203e5a` 和较亮边框突出主题，仓库节点保持 `#162b40`。SVG 固有尺寸约为 1753 × 3251，两倍 PNG 为 **3506 × 6502 像素**。文档展示 SVG，点击打开固定公共提交的 PNG 原始地址，浏览器可切换原始尺寸并滚动查看。

[交付与数据库补图](knowledge-delivery-storage.svg)保留上一版的流程和 D1～D7 存储解释，三种文件 `knowledge-delivery-storage.mmd/svg/png` 是原图的字节一致副本，PNG 为 **2474 × 5124**。它保留作交付流程参考，数据库关系主入口已改为下方的新图；生成时将下方命令文件名改为 `knowledge-delivery-storage`。保留副本中的固定 SVG ID 不影响以独立图片展示。

```sh
mmdc -i docs/diagrams/knowledge-technical-roadmap.mmd -o docs/diagrams/knowledge-technical-roadmap.svg -b '#181a1b' -I knowledge-technical-roadmap
mmdc -i docs/diagrams/knowledge-technical-roadmap.mmd -o docs/diagrams/knowledge-technical-roadmap.png -b '#181a1b' -I knowledge-technical-roadmap -s 2
```

提交前核对六项技术的目标仓库和线上用途、9 仓覆盖、模型与内容端口边界、计划状态及 D 编号；检查节点和边标签是否裁切、原图点击放大是否可用。工作台同步两张图各自的 Mermaid/SVG/PNG 快照，保持字节一致，并补充私有实现文件导航。原协作图继续说明组件如何协作，技术主图说明方法如何应用，交付补图说明先做什么及数据落点。

<a id="database-map"></a>

## 从数据库展开管理者与使用方

[数据库关系图与七张表](../DATABASE_MAP.md) · [高清原图](https://github.com/kongbu0621/infra-model-runtime/raw/5e9a05d62b1a11f276df93ac182231a439b26557/docs/diagrams/knowledge-database-map.png) · [SVG](knowledge-database-map.svg) · [Mermaid 图源](knowledge-database-map.mmd)

`knowledge-database-map.mmd` 是数据库视图唯一图源。按 D1～D7 七组存储分别展开相关仓库，共 **33 个可见节点（7 存储、25 仓库关系、1 图例）、25 条用途连线**，覆盖同样的 9 个仓库。**9 条实线**表示管理所属记录，**16 条虚线**表示经接口使用、引用或交回宿主保存。计划/可选状态按文字区分，不按线型推断。

每组左侧是存储、右侧纵向排列参与仓库；D3 文件与 D7 派生索引用圆角框，五组 SQLite 状态/内容存储用圆柱。D2 是可对应多个物理实例的逻辑角色，D7 不包括未经确认的 Graphiti 时态事实存储。组间不可见连线只控制排版。

沿用固定深蓝配色，并为连线标签设置完全不透明背景，避免线条穿过文字。SVG 固有尺寸约 **925 × 3947**，两倍 PNG 为 **1850 × 7894**；点击打开固定提交的原始 PNG，可切换原始尺寸并滚动查看。

```sh
mmdc -i docs/diagrams/knowledge-database-map.mmd -o docs/diagrams/knowledge-database-map.svg -b '#181a1b' -I knowledge-database-map
mmdc -i docs/diagrams/knowledge-database-map.mmd -o docs/diagrams/knowledge-database-map.png -b '#181a1b' -I knowledge-database-map -s 2
```

仍使用本页记录的 Mermaid/Firefox 配置。提交前按七张表逐行核对 4/8/2/3/2/3/3 条关系、所属记录和访问方式，检查已实现/计划边界、文字完整、深蓝配色及原图放大。工作台同步三份图资产及共享说明，私有实现入口单列。


## 九仓组件架构图

[架构说明](../ARCHITECTURE_MAPS.md#architecture) · [高清原图](https://github.com/kongbu0621/infra-model-runtime/raw/5e9a05d62b1a11f276df93ac182231a439b26557/docs/diagrams/knowledge-component-architecture.png) · [SVG](knowledge-component-architecture.svg) · [Mermaid 图源](knowledge-component-architecture.mmd)

`knowledge-component-architecture.mmd` 保留原架构关系和实线／虚线含义，工作台与经验库标明已确认的仓库名；Ledger 内容节点与数据库说明一致，标注当前 SQLite 元数据与 BLOB。支撑资料和业务应用是上下文角色，不增加九仓核心范围。

架构图使用固定深蓝配色：背景 `#181a1b`、节点 `#162b40`、文字 `#98c8ff`、细灰连线 `#777e87`。预先导出图片，避免 GitHub 的 Mermaid 默认主题改变颜色。沿用 Mermaid CLI 12.2.0、Mermaid 12.3.0、Firefox 与 Noto Sans CJK SC；不增加产品运行依赖。

```sh
mmdc -i docs/diagrams/knowledge-component-architecture.mmd -o docs/diagrams/knowledge-component-architecture.svg -b '#181a1b' -I knowledge-component-architecture
mmdc -i docs/diagrams/knowledge-component-architecture.mmd -o docs/diagrams/knowledge-component-architecture.png -b '#181a1b' -I knowledge-component-architecture -s 2
```

图片和“高清原图”指向本仓 `/raw/<保存图片的提交>/docs/diagrams/` 下的 PNG，避开 SVG/blob 预览页。浏览器打开原图后可点击切换适合窗口与原始尺寸，并滚动查看细节；私有仓库沿用原访问权限。修改图稿时同步更新图片文件和固定链接。普通文档导航、SVG 和 Mermaid 图源均使用本仓相对路径。

## 共享来源核对

本套说明沿用 [llm-wiki-core 固定公开版本](https://github.com/kongbu0621/llm-wiki-core/tree/c94f1c4f1973bf3bd17d194071a5bb9e195dcc26/docs) 的协作、技术应用及数据库图文；本次将架构 Mermaid 改为同配色图片，名称与存储标签如上对齐。此链接仅用于核对来源，正常阅读不需要跳到上游。各仓的产品能力、安装和验收状态仍以各仓原有文档为准。

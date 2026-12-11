---
name: pptxgenjs
display_name: PptxGenJS PowerPoint 生成
description: 使用 PptxGenJS 库通过 JavaScript/TypeScript 生成 PowerPoint 演示文稿（.pptx），支持文本、表格、图表、图片、形状、媒体等元素
enabled: true
config:
  library: pptxgenjs
  version: "4.0.1"
  source: https://github.com/gitbrent/PptxGenJS
  license: MIT
---

# PptxGenJS — JavaScript PowerPoint 生成库

## 概述

PptxGenJS 是一个纯 JavaScript 库，用于程序化创建 PowerPoint 演示文稿（.pptx 文件），支持 Node.js、浏览器、React、Vite、Electron 等环境。生成的 .pptx 文件兼容 Microsoft PowerPoint、Apple Keynote、LibreOffice Impress 和 Google Slides。

## 安装

```bash
npm install pptxgenjs
```

CDN 方式（浏览器）：
```html
<script src="https://cdn.jsdelivr.net/gh/gitbrent/pptxgenjs/dist/pptxgen.bundle.js"></script>
```

## 基本用法

### ES6 / TypeScript / Node.js

```typescript
import pptxgen from "pptxgenjs";

// 1. 创建演示文稿
let pres = new pptxgen();

// 2. 添加幻灯片
let slide = pres.addSlide();

// 3. 添加内容（文本、表格、图片、图表等）
slide.addText("Hello World!", { x: 1, y: 1, fontSize: 24, color: "363636" });

// 4. 保存文件
pres.writeFile({ fileName: "output.pptx" });
```

### 浏览器

```javascript
let pres = new PptxGenJS();
let slide = pres.addSlide();
slide.addText("Hello World!", { x: 1, y: 1, fontSize: 24, color: "363636" });
pres.writeFile({ fileName: "output.pptx" });
```

## 核心 API

### Presentation（演示文稿）

| 方法 | 说明 |
|------|------|
| `new pptxgen()` | 创建新演示文稿 |
| `addSlide()` | 添加新幻灯片，返回 Slide 对象 |
| `addMaster(opts)` | 添加幻灯片母版（模板） |
| `writeFile(opts?)` | 保存为 .pptx 文件 |
| `tableToSlides(tableId)` | 将 HTML `<table>` 转换为幻灯片 |
| `layout` | 设置布局（"LAYOUT_WIDE" 等） |

### Slide（幻灯片）

| 方法 | 说明 |
|------|------|
| `addText(text, opts?)` | 添加文本框，opts: { x, y, w, h, fontSize, color, bold, align, ... } |
| `addTable(rows, opts?)` | 添加表格，rows 为二维数组 |
| `addShape(shapeName, opts?)` | 添加形状 |
| `addImage(opts)` | 添加图片，opts: { path/url/data, x, y, w, h } |
| `addChart(chartType, chartData, opts?)` | 添加图表 |
| `addNotes(notes)` | 添加演讲者备注 |
| `addMedia(opts)` | 添加音视频媒体 |
| `background` | 幻灯片背景（颜色或图片） |

### 位置与尺寸

- 幻灯片尺寸默认 10x5.625 英寸（宽屏）
- 所有坐标和尺寸单位为英寸
- `opts.x` / `opts.y`: 左上角位置
- `opts.w` / `opts.h`: 宽高

### 图表类型（chartType）

`BAR`, `LINE`, `PIE`, `DOUGHNUT`, `SCATTER`, `AREA`, `RADAR`, `BUBBLE` 等

```typescript
let chartData = [
  { name: "Q1", labels: ["Jan","Feb","Mar"], values: [10, 20, 30] }
];
slide.addChart(pres.charts.BAR, chartData, { x: 1, y: 1, w: 8, h: 4 });
```

### 表格用法

```typescript
let rows = [
  ["名称", "销量", "增长率"],
  ["产品A", 1200, "15%"],
  ["产品B", 850,  "8%"]
];
slide.addTable(rows, {
  x: 0.5, y: 1, w: 9,
  border: { type: "solid", pt: 1, color: "CFCFCF" },
  fontFace: "Microsoft YaHei",
  fontSize: 12
});
```

### 文本样式

```typescript
let textOpts = {
  x: 1, y: 2, w: 8, h: 2,
  fontSize: 18,
  color: "333333",
  bold: true,
  italic: false,
  align: "center",
  valign: "middle",
  fontFace: "Microsoft YaHei",
  bullet: true,
  lineSpacing: 24
};
slide.addText("演示文稿标题", textOpts);
```

### 图片添加

```typescript
// 本地图片
slide.addImage({ path: "./images/logo.png", x: 0.5, y: 0.5, w: 2, h: 1 });

// 网络图片
slide.addImage({ url: "https://example.com/photo.jpg", x: 1, y: 1, w: 6, h: 4 });

// Base64
slide.addImage({ data: "data:image/png;base64,...", x: 1, y: 1, w: 4, h: 3 });
```

### 母版/模板

```typescript
pres.defineSlideMaster({
  title: "CORPORATE_MASTER",
  background: { color: "FFFFFF" },
  objects: [
    { rect: { x: 0, y: 0, w: 10, h: 0.75, fill: { color: "2E86C1" } } },
    { text: { text: "公司演示", options: { x: 0.5, y: 0.15, fontSize: 12, color: "FFFFFF" } } },
    { text: { text: "© 2025", options: { x: 9, y: 5.2, fontSize: 8, color: "999999" } } }
  ]
});
let slide = pres.addSlide("CORPORATE_MASTER");
```

### 导出格式

```typescript
// 下载文件
pres.writeFile({ fileName: "report.pptx" });

// Base64
let base64 = await pres.write({ outputType: "base64" });

// Blob
let blob = await pres.write({ outputType: "blob" });

// Node.js Buffer
let buffer = await pres.write({ outputType: "nodebuffer" });

// Stream (Node.js)
let stream = await pres.write({ outputType: "stream" });
```

## 注意事项

1. 必填参数：`addText` 的 `text` 参数，`addTable` 的 `rows` 参数
2. 坐标单位为英寸，幻灯片尺寸默认 10x5.625 英寸
3. 图表数据格式：`[{ name, labels[], values[] }]`
4. 图片支持本地路径、URL 和 Base64 三种格式
5. 生成 .pptx 文件不需要安装 PowerPoint

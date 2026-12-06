---
name: night-review
description: 持续供电老化的夜间稳定性、单台离线和同批对照。
metadata:
  title: 夜间掉线复盘
  detail: summary
  version: "1"
  examples: "昨晚挂测稳不稳|昨夜有哪几台掉过线|昨晚掉了几次"
  sections: "掉线次数|观测不足|证据明细"
---

冻结当前项目的运行批次、授权通道和夜间时段。按有效心跳合并离线区间，保留未覆盖时段。仅在同批同期数据可核对时作对照。

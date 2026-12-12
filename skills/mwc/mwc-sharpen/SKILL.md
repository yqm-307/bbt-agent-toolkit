---
name: mwc-sharpen
description: "Use when 需要把模糊任务变深不变大，先想清楚再动手。触发词：sharpen、加深一下、想清楚。"
related_skills: []
---

# mwc-sharpen — 任务锐化

把一个任务变深，不是变大。先回答四个问题，再重写 prompt。

## 四个问题

1. 顶级专业人士会做什么你没要求的？
2. 他们会从什么最原始的材料开始，而不是消化过的二手信息？
3. 他们会用什么具体的方法和工具？
4. 除了你或我，还有什么能证明结果是对的？

## 执行

先逐个回答这四个问题，然后基于答案重写原始 prompt。重写后的 prompt 要求执行者：实验能裁决的选择，先做用完即弃的原型，按观察结果推荐选项；实验裁决不了的产品或偏好选择，留给用户拍板，不替他选。

## 边界

- 只加深，不扩大范围
- 重写后的 prompt 要能直接执行
- 如果原 prompt 已经很锐利，说「已经很清楚了，不需要再锐化」然后停

原型裁决方法改编自 [pstack 的 `sharpen` 技能](https://github.com/backnotprop/pstack/blob/75cd8e69b29b5bc306e1ecc8d735950de5fb8323/skills/sharpen/SKILL.md)，见随附的 [MIT 许可证](LICENSE-pstack)。

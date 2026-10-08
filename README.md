## 介绍
[![skills.sh](https://skills.sh/b/Hu-Wentao/wyatt_skills)](https://skills.sh/Hu-Wentao/wyatt_skills)

常用skill集合

## 本仓库 Skills

### 项目生命周期

- [`project-governance`](skills/project-governance)：路由需求、基线、计划、文档、发布、缺陷与验证治理；不负责 Skill 发布或本地 worktree 生命周期。

### Skill 工具

- [`skillcraft`](skills/skillcraft)：创建、修订、验证和发布 Skill 的唯一公开入口。共享 Skill 修订默认通过确定性 runner 完成测试、精确提交、推送、逐名 update 与安装校验；项目私有 Skill 留在所属项目 Git 流程。
- [`sync-skill-repo`](skills/sync-skill-repo)：`disable-model-invocation` 的隐藏兼容后端，仅供 `skillcraft` runner 或显式兼容调用。

### Web & Landing

- [`landing-creator`](skills/landing-creator)：创建与修订 landing 的两个入口：确认内容后用 Astro 新建，或扫描现有页并按确认方案修订；区分事实、假设与设计决定。

### Flutter & Dart

- [`create-dart-bg-activity`](skills/create-dart-bg-activity)：创建由 launchd 管理的 Dart macOS 后台进程。
- [`flutter-slang-i18n`](skills/flutter-slang-i18n)：为 Flutter 项目添加和维护 Slang 国际化。
- [`release-dart-package-action`](skills/release-dart-package-action)：通过 Git tag 和 GitHub Actions 发布 Dart/Flutter package。
- [`flutter-web-forge`](skills/flutter-web-forge)：构建并发布 Flutter Web（JS/WASM）到 S3 兼容存储或自托管静态站。
- [`flutter-web-icon-swap`](skills/flutter-web-icon-swap)：替换 Flutter Web 默认图标（favicon、PWA、maskable）并验证缓存。

### Git 工作流

- [`git-worktree`](skills/git-worktree)：只管理本地 Git worktree/branch 的创建、交付、合并、保留、救援与安全清理；不 push。

### 基础设施与安全

- [`host-governance`](skills/host-governance)：治理跨项目共享的主机基础设施，以及 Caddy、Tailscale、Cloudflare 和服务暴露变更。
- [`install-xray-reality`](skills/install-xray-reality)：安装、配置并加固 Xray REALITY 服务。

### Python UI

- [`edit-streamlit`](skills/edit-streamlit)：构建、调试和重构 Streamlit 应用。

### 知识与文档

- [`queryable-markdown`](skills/queryable-markdown)：只读查询普通 Markdown，批量查询 Markdown 集合，并创建、维护、编辑和安全批量更新具有持久化查询契约的 Markdown 文档。
- [`write-technical-docs`](skills/write-technical-docs)：依据 Google Developer Documentation Style Guide 撰写、改写和审校开发者文档。

### Token 实验

- [`burn-tokens-fast`](skills/burn-tokens-fast)：记录高 Token 消耗、低日常收益的开发活动。

## 安装
> 方式1. 通过 pnpm dlx 临时使用 vercel agent-skills 安装本仓库技能

```bash
npx skills add Hu-Wentao/wyatt_skills
```

> 方式2. 通过 pnpm 安装 vercel agent-skills 后, 安装本仓库技能
```bash
# 全局安装 skills
pnpm add -g skills

# 再执行添加命令
skills add Hu-Wentao/wyatt_skills
```


## 其他常用Skills

### openai/anthropics/flutter 官方skill
```bash
npx skills add openai/skills
npx skills add anthropics/skills
npx skills add flutter/skills
```

### Web & 浏览器
- [`nextjs-application-performance`](skills/nextjs-application-performance)：设计、检测和优化 Next.js 应用的数据、渲染、用户感知与生产运行性能。
- Next.js 网站开发
```bash
npx skills add vercel-labs/agent-skills
```
- ChromeCDP
```bash
npx skills add pasky/chrome-cdp-skill
```
- 给Agent使用的智能curl，用于替代一次性py脚本
```bash
npx skills add yusukebe/ax 
```

### 文档材料制作
- 幻灯片制作
```bash
npx skills add slidevjs/slidev
```
- 视频制作
```bash
npx skills add remotion-dev/skills
```

### Flutter
E2E测试 https://ai-dashboad.github.io/flutter-skill/
```bash
pnpm install -g flutter-skill
```

flowr-mvvm
```bash
npx skills add Hu-Wentao/flowr
```

## 常用Skills资源
- https://github.com/anthropics/skills
- https://github.com/vercel-labs/agent-skills
- https://vercel.com/docs/agent-resources/skills

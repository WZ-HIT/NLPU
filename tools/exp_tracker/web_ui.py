"""Google Cloud Console / Material 3 single-page frontend and standalone offline HTML builder."""

from __future__ import annotations

import json
from typing import Any


WEB_UI_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>NLPU Experiment Console · 实验目标树与进展管理</title>
  <style>
    :root {
      --bg-canvas: #F8F9FA;
      --bg-surface: #FFFFFF;
      --bg-subtle: #F1F3F4;
      --bg-hover: #F5F8FD;
      --bg-selected: #E8F0FE;
      --ink-primary: #202124;
      --ink-secondary: #5F6368;
      --ink-tertiary: #80868B;
      --border: #DADCE0;
      --border-strong: #BDC1C6;
      --g-blue: #1A73E8;
      --g-blue-hover: #1557B0;
      --g-blue-soft: #E8F0FE;
      --g-green: #1E8E3E;
      --g-green-soft: #E6F4EA;
      --g-amber: #B06000;
      --g-amber-border: #F9AB00;
      --g-amber-soft: #FEF7E0;
      --g-red: #D93025;
      --g-red-soft: #FCE8E6;
      --g-teal: #007B83;
      --g-teal-soft: #E4F7FB;
      --g-purple: #8430CE;
      --g-purple-soft: #F3E8FD;
      --shadow-sm: 0 1px 2px rgba(60,64,67,0.12), 0 1px 3px 1px rgba(60,64,67,0.06);
      --shadow-md: 0 4px 12px rgba(60,64,67,0.16);
      --shadow-lg: 0 12px 36px rgba(60,64,67,0.24);
      --font-sans: "Google Sans", "Inter", "Roboto", "PingFang SC", "Noto Sans CJK SC", "Microsoft YaHei", system-ui, -apple-system, sans-serif;
      --font-mono: "JetBrains Mono", "Roboto Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
    }

    html[data-theme="dark"] {
      --bg-canvas: #131314;
      --bg-surface: #1E1F20;
      --bg-subtle: #282A2C;
      --bg-hover: #242830;
      --bg-selected: #1F3760;
      --ink-primary: #E3E3E3;
      --ink-secondary: #A8C7FA;
      --ink-tertiary: #8E918F;
      --border: #3C4043;
      --border-strong: #5F6368;
      --g-blue: #8AB4F8;
      --g-blue-hover: #AECBFA;
      --g-blue-soft: #1F3760;
      --g-green: #81C995;
      --g-green-soft: #133820;
      --g-amber: #FDD663;
      --g-amber-border: #F9AB00;
      --g-amber-soft: #3B2E08;
      --g-red: #F28B82;
      --g-red-soft: #441C19;
      --g-teal: #78D9EC;
      --g-teal-soft: #0F353C;
      --g-purple: #D7AEFB;
      --g-purple-soft: #361E52;
      --shadow-sm: 0 1px 3px rgba(0,0,0,0.4);
      --shadow-md: 0 6px 16px rgba(0,0,0,0.5);
      --shadow-lg: 0 16px 42px rgba(0,0,0,0.65);
    }

    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      height: 100%;
      font-family: var(--font-sans);
      font-size: 14px;
      line-height: 1.55;
      color: var(--ink-primary);
      background: var(--bg-canvas);
      -webkit-font-smoothing: antialiased;
    }
    body {
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    button, input, select, textarea { font: inherit; color: inherit; }

    /* Tier 1: Top Utility App Bar (Google Cloud Console Style — zero overlap at any width) */
    .app-bar {
      min-height: 52px;
      background: var(--bg-surface);
      border-bottom: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      padding: 7px 18px;
      gap: 8px 16px;
      flex-shrink: 0;
      z-index: 30;
    }
    .brand-cluster {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
      flex: 1 1 340px;
      overflow: hidden;
    }
    .g-logo {
      width: 28px;
      height: 28px;
      border-radius: 7px;
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 2px;
      padding: 4px;
      background: var(--bg-subtle);
      border: 1px solid var(--border);
      flex-shrink: 0;
    }
    .g-logo span:nth-child(1) { background: #4285F4; border-radius: 2px; }
    .g-logo span:nth-child(2) { background: #EA4335; border-radius: 2px; }
    .g-logo span:nth-child(3) { background: #FBBC05; border-radius: 2px; }
    .g-logo span:nth-child(4) { background: #34A853; border-radius: 2px; }
    .brand-title {
      font-weight: 600;
      font-size: 15.5px;
      letter-spacing: -0.01em;
      white-space: nowrap;
      flex-shrink: 0;
    }
    .project-select {
      height: 34px;
      padding: 0 10px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bg-subtle);
      font-weight: 500;
      min-width: 150px;
      max-width: 340px;
      flex: 0 1 320px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      cursor: pointer;
    }
    .action-cluster {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 7px;
      flex-shrink: 0;
    }

    /* Tier 2: Google Material Secondary Navigation Tab Strip + Text Mode Switch */
    .sub-nav-bar {
      min-height: 44px;
      background: var(--bg-surface);
      border-bottom: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      padding: 0 18px;
      gap: 6px 16px;
      flex-shrink: 0;
      z-index: 25;
    }
    .nav-tabs {
      display: flex;
      align-items: center;
      gap: 4px;
      overflow-x: auto;
      scrollbar-width: none;
      max-width: 100%;
    }
    .nav-tabs::-webkit-scrollbar { display: none; }
    .nav-tab {
      height: 43px;
      padding: 0 14px;
      border: 0;
      background: transparent;
      color: var(--ink-secondary);
      font-weight: 500;
      font-size: 13.5px;
      cursor: pointer;
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      white-space: nowrap;
      flex-shrink: 0;
    }
    .nav-tab:hover { color: var(--ink-primary); background: var(--bg-hover); }
    .nav-tab.active { color: var(--g-blue); font-weight: 600; }
    .nav-tab.active::after {
      content: "";
      position: absolute;
      left: 10px;
      right: 10px;
      bottom: 0;
      height: 3px;
      border-radius: 3px 3px 0 0;
      background: var(--g-blue);
    }

    /* Buttons & Chips */
    .btn {
      height: 34px;
      padding: 0 12px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bg-surface);
      color: var(--ink-primary);
      font-weight: 500;
      font-size: 13px;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      white-space: nowrap;
      transition: background 0.12s, border-color 0.12s;
    }
    .btn:hover:not(:disabled) { background: var(--bg-subtle); border-color: var(--border-strong); }
    .btn:disabled { opacity: 0.5; cursor: not-allowed; }
    .btn-primary {
      background: var(--g-blue);
      border-color: var(--g-blue);
      color: #FFFFFF;
    }
    html[data-theme="dark"] .btn-primary { color: #131314; }
    .btn-primary:hover:not(:disabled) { background: var(--g-blue-hover); border-color: var(--g-blue-hover); }
    .btn-tonal {
      background: var(--g-blue-soft);
      border-color: transparent;
      color: var(--g-blue);
    }
    .btn-tonal:hover:not(:disabled) { filter: brightness(0.96); }
    .btn-sm { height: 28px; padding: 0 9px; font-size: 12px; border-radius: 5px; }

    .badge-count {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 18px;
      height: 18px;
      padding: 0 5px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      background: var(--g-red);
      color: #fff;
    }
    .badge-count.blue { background: var(--g-blue); }

    .chip {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 500;
      max-width: 100%;
      white-space: normal;
      overflow-wrap: anywhere;
      line-height: 1.4;
      border: 1px solid transparent;
    }
    .chip-validated, .chip-completed, .chip-answered, .chip-supports { background: var(--g-green-soft); color: var(--g-green); }
    .chip-active, .chip-running { background: var(--g-blue-soft); color: var(--g-blue); }
    .chip-mixed, .chip-finding_warning, .chip-partial, .chip-partially_supports, .chip-revised { background: var(--g-amber-soft); color: var(--g-amber); }
    .chip-falsified, .chip-challenges { background: var(--g-red-soft); color: var(--g-red); }
    .chip-infra, .chip-prepared, .chip-prepared_only, .chip-unanswered, .chip-inconclusive { background: var(--g-teal-soft); color: var(--g-teal); }
    .chip-sealed_run { background: var(--g-green-soft); color: var(--g-green); border-color: rgba(30,142,62,0.25); }
    .chip-offline_replay { background: var(--g-blue-soft); color: var(--g-blue); border-color: rgba(26,115,232,0.25); }
    .chip-oracle_upper_bound { background: var(--g-purple-soft); color: var(--g-purple); border-color: rgba(132,48,206,0.25); }

    /* Tier 3: Filter & Search Bar */
    .filter-bar {
      min-height: 44px;
      background: var(--bg-surface);
      border-bottom: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      padding: 6px 18px;
      gap: 8px 12px;
      flex-shrink: 0;
    }
    .filter-left {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      flex: 1 1 auto;
      min-width: 0;
    }
    .filter-right {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-shrink: 0;
      padding: 4px 0;
    }
    .search-input {
      width: 260px;
      max-width: 100%;
      flex: 1 1 200px;
      height: 32px;
      padding: 0 10px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bg-canvas);
      font-size: 13px;
    }
    .search-input:focus { outline: 2px solid var(--g-blue); border-color: transparent; }
    .filter-select {
      height: 32px;
      padding: 0 8px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bg-canvas);
      font-size: 12.5px;
      max-width: 190px;
    }
    .segmented {
      display: inline-flex;
      border: 1px solid var(--border);
      border-radius: 6px;
      overflow: hidden;
      background: var(--bg-subtle);
    }
    .segmented button {
      border: 0;
      background: transparent;
      padding: 4px 10px;
      font-size: 12px;
      font-weight: 500;
      color: var(--ink-secondary);
      cursor: pointer;
    }
    .segmented button.active {
      background: var(--bg-surface);
      color: var(--g-blue);
      font-weight: 600;
      box-shadow: var(--shadow-sm);
    }

    /* Main Split Workspace (Flex-1 fills exact remaining viewport height; minmax(0,1fr) prevents right-edge overflow) */
    .workspace {
      display: grid;
      grid-template-columns: minmax(360px, 44%) minmax(0, 1fr);
      flex: 1 1 auto;
      min-height: 0;
      overflow: hidden;
    }
    .tree-pane {
      background: var(--bg-canvas);
      border-right: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      position: relative;
      overflow: hidden;
    }
    .tree-toolbar {
      padding: 8px 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      border-bottom: 1px solid var(--border);
      background: var(--bg-surface);
      font-size: 12px;
      color: var(--ink-secondary);
      gap: 8px;
    }
    .svg-viewport {
      flex: 1;
      overflow: auto;
      position: relative;
      cursor: grab;
      background-image: radial-gradient(var(--border) 1px, transparent 1px);
      background-size: 20px 20px;
    }
    .svg-viewport:active { cursor: grabbing; }
    .outline-viewport {
      flex: 1;
      overflow: auto;
      padding: 12px;
      background: var(--bg-surface);
      display: none;
    }
    .outline-item {
      padding: 8px 10px;
      border-radius: 6px;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 3px;
      border: 1px solid transparent;
    }
    .outline-item:hover { background: var(--bg-hover); }
    .outline-item.selected { background: var(--bg-selected); border-color: var(--g-blue); }
    .outline-item.dimmed { opacity: 0.35; }

    /* Detail Pane */
    .detail-pane {
      min-width: 0;
      overflow-y: auto;
      overflow-x: hidden;
      padding: 20px 26px 64px;
      background: var(--bg-canvas);
    }
    .surface-card {
      background: var(--bg-surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 18px 20px;
      margin-bottom: 16px;
      box-shadow: var(--shadow-sm);
    }
    .breadcrumb {
      font-size: 12px;
      color: var(--ink-secondary);
      margin-bottom: 8px;
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
    }
    .breadcrumb button {
      border: 0;
      background: none;
      padding: 0;
      color: var(--g-blue);
      cursor: pointer;
    }
    .breadcrumb button:hover { text-decoration: underline; }
    .node-header {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 16px;
      flex-wrap: wrap;
    }
    .node-title {
      margin: 4px 0 8px;
      font-size: 21px;
      font-weight: 600;
      letter-spacing: -0.015em;
      line-height: 1.3;
    }
    .hypothesis-box {
      margin-top: 12px;
      padding: 11px 14px;
      border-radius: 8px;
      background: var(--bg-subtle);
      border-left: 4px solid var(--g-blue);
      font-size: 13.5px;
    }
    .summary-prose {
      margin-top: 12px;
      white-space: pre-wrap;
      font-size: 14px;
      line-height: 1.68;
    }
    .dual-compare-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
      margin-top: 8px;
    }
    .dual-col {
      padding: 11px 13px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--bg-canvas);
      white-space: pre-wrap;
      font-size: 13.2px;
    }
    .dual-col-label {
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      color: var(--ink-secondary);
      margin-bottom: 6px;
      display: block;
    }

    /* RQ List inside Node */
    .section-heading {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin: 18px 0 10px;
    }
    .section-heading h2 {
      margin: 0;
      font-size: 15px;
      font-weight: 600;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .rq-item {
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
      margin-bottom: 10px;
      background: var(--bg-surface);
    }
    .rq-item-head {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 10px;
    }
    .rq-meta-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 8px 14px;
      margin-top: 8px;
      font-size: 12.8px;
      color: var(--ink-secondary);
    }
    .rq-meta-grid strong { color: var(--ink-primary); }

    /* Experiment Card */
    .exp-card {
      background: var(--bg-surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 18px 20px;
      margin-bottom: 16px;
      box-shadow: var(--shadow-sm);
      transition: border-color 0.15s, box-shadow 0.15s;
    }
    .exp-card.focused {
      border-color: var(--g-blue);
      box-shadow: 0 0 0 2px var(--g-blue-soft), var(--shadow-md);
    }
    .exp-head {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      flex-wrap: wrap;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--border);
    }
    .exp-title {
      margin: 5px 0 4px;
      font-size: 16.5px;
      font-weight: 600;
    }
    .metrics-strip {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 10px;
      margin: 14px 0;
    }
    .metric-tile {
      padding: 10px 12px;
      border-radius: 8px;
      background: var(--bg-subtle);
      border: 1px solid var(--border);
    }
    .metric-tile .m-label {
      font-size: 11px;
      color: var(--ink-secondary);
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.03em;
    }
    .metric-tile .m-val {
      margin-top: 3px;
      font-family: var(--font-mono);
      font-size: 13.5px;
      font-weight: 600;
      color: var(--ink-primary);
      overflow-wrap: anywhere;
    }
    .metric-tile .m-sub {
      margin-top: 2px;
      font-size: 11.5px;
      color: var(--ink-secondary);
    }

    .five-elements {
      display: grid;
      gap: 10px;
      margin-top: 12px;
    }
    .el-row {
      padding: 11px 14px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--bg-canvas);
    }
    .el-label {
      font-size: 12px;
      font-weight: 600;
      color: var(--g-blue);
      margin-bottom: 4px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .el-body {
      white-space: pre-wrap;
      font-size: 13.6px;
      line-height: 1.62;
    }
    .warning-banner {
      margin-top: 8px;
      padding: 8px 12px;
      border-radius: 6px;
      background: var(--g-amber-soft);
      border: 1px solid var(--g-amber-border);
      color: var(--g-amber);
      font-size: 12.5px;
    }
    .relations-bar, .artifacts-bar {
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
      margin-top: 12px;
      align-items: center;
    }
    .rel-pill, .art-pill {
      padding: 4px 10px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bg-surface);
      font-size: 12px;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
    }
    .rel-pill:hover, .art-pill:hover {
      border-color: var(--g-blue);
      color: var(--g-blue);
      background: var(--bg-hover);
    }

    .rq-bindings-section {
      margin-top: 12px;
      padding-top: 10px;
      border-top: 1px dashed var(--border);
    }
    .rq-bindings-title {
      font-size: 12px;
      font-weight: 600;
      color: var(--ink-secondary);
      margin-bottom: 7px;
    }
    .rq-bindings-list {
      display: grid;
      gap: 7px;
    }
    .rq-binding-card {
      display: flex;
      align-items: flex-start;
      gap: 10px;
      padding: 9px 12px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--bg-canvas);
      min-width: 0;
    }
    .rq-binding-badge {
      flex-shrink: 0;
      white-space: nowrap;
      cursor: pointer;
    }
    .rq-binding-content {
      flex: 1 1 auto;
      min-width: 0;
      font-size: 13.2px;
      line-height: 1.58;
      color: var(--ink-primary);
      white-space: normal;
      overflow-wrap: anywhere;
    }
    .rq-binding-question {
      display: block;
      font-size: 12px;
      color: var(--ink-secondary);
      margin-bottom: 3px;
    }

    /* Full-page Views (RQ Matrix, Comparison, Glossary) */
    .full-view {
      display: none;
      flex: 1 1 auto;
      min-height: 0;
      overflow-y: auto;
      padding: 22px 28px 64px;
    }
    .full-view.active { display: block; }
    .workspace.hidden { display: none; }

    .data-table {
      width: 100%;
      border-collapse: collapse;
      background: var(--bg-surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
      font-size: 13.2px;
    }
    .data-table th, .data-table td {
      padding: 11px 14px;
      border-bottom: 1px solid var(--border);
      border-right: 1px solid var(--border);
      text-align: left;
      vertical-align: top;
    }
    .data-table th {
      background: var(--bg-subtle);
      font-weight: 600;
      color: var(--ink-secondary);
      font-size: 12px;
    }
    .data-table tr:last-child td { border-bottom: 0; }

    /* Modal / Drawer */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(15, 23, 42, 0.48);
      display: none;
      align-items: center;
      justify-content: center;
      z-index: 80;
      padding: 20px;
    }
    .modal-backdrop.open { display: flex; }
    .modal-box {
      background: var(--bg-surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      width: min(920px, 96vw);
      max-height: 90vh;
      display: flex;
      flex-direction: column;
      box-shadow: var(--shadow-lg);
    }
    .modal-head {
      padding: 15px 20px;
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .modal-head h3 { margin: 0; font-size: 16px; }
    .modal-body {
      padding: 18px 20px;
      overflow-y: auto;
      flex: 1;
    }
    .modal-foot {
      padding: 12px 20px;
      border-top: 1px solid var(--border);
      display: flex;
      justify-content: flex-end;
      gap: 8px;
    }
    .form-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }
    .form-field { display: flex; flex-direction: column; gap: 4px; margin-bottom: 10px; }
    .form-field.full { grid-column: 1 / -1; }
    .form-field label { font-size: 12px; font-weight: 600; color: var(--ink-secondary); }
    .form-field input, .form-field select, .form-field textarea {
      padding: 8px 10px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bg-canvas);
      font-size: 13.5px;
    }
    .form-field textarea { min-height: 76px; resize: vertical; }
    pre.code-preview {
      margin: 0;
      padding: 14px;
      border-radius: 8px;
      background: var(--bg-subtle);
      border: 1px solid var(--border);
      font-family: var(--font-mono);
      font-size: 12.5px;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
    }
    .toast {
      position: fixed;
      bottom: 20px;
      right: 24px;
      padding: 11px 16px;
      border-radius: 8px;
      background: #202124;
      color: #fff;
      font-size: 13px;
      box-shadow: var(--shadow-md);
      z-index: 120;
      display: none;
      max-width: 440px;
    }
    .toast.show { display: block; }

    /* SVG Tree Node styling */
    .svg-edge { fill: none; stroke: var(--border-strong); stroke-width: 1.7; }
    .svg-rel-edge { fill: none; stroke-width: 2; stroke-dasharray: 5 4; opacity: 0.9; }
    .svg-node-rect { fill: var(--bg-surface); stroke: var(--border); stroke-width: 1.3; rx: 9; transition: stroke 0.15s; }
    .svg-node-group { cursor: pointer; }
    .svg-node-group:hover .svg-node-rect { stroke: var(--g-blue); stroke-width: 1.8; }
    .svg-node-group.selected .svg-node-rect { stroke: var(--g-blue); stroke-width: 2.4; fill: var(--bg-selected); }
    .svg-node-group.dimmed { opacity: 0.28; }

    @media (max-width: 1100px) {
      html, body { height: auto; overflow: auto; }
      .workspace { grid-template-columns: 1fr; height: auto; overflow: visible; flex: none; }
      .tree-pane { height: 460px; border-right: 0; border-bottom: 1px solid var(--border); }
      .detail-pane { height: auto; }
      .full-view { height: auto; overflow: visible; flex: none; }
      .metrics-strip { grid-template-columns: 1fr 1fr; }
    }
  </style>
</head>
<body>
  <header class="app-bar">
    <div class="brand-cluster">
      <div class="g-logo" aria-hidden="true"><span></span><span></span><span></span><span></span></div>
      <span class="brand-title">Experiment Goal-Tree</span>
      <select id="projectSelect" class="project-select" title="切换研究课题总目标树"></select>
      <button id="newProjectBtn" class="btn btn-sm write-only" title="新建一棵独立研究课题树">+ 新课题</button>
    </div>

    <div class="action-cluster">
      <button id="scanBtn" class="btn btn-tonal write-only" title="扫描各 Git worktree、/data2 实验账本、分析目录与活跃进程">
        一键扫描最新进展 <span id="inboxBadge" class="badge-count" style="display:none">0</span>
      </button>
      <button id="importMdBtn" class="btn write-only" title="粘贴或选择晦涩 Agent 报告，一键拆解五要素并重写成大白话">导入报告拆解</button>
      <button id="exportHtmlBtn" class="btn" title="导出零依赖单文件离线交互 HTML">导出离线 HTML</button>
      <button id="settingsBtn" class="btn btn-sm write-only" title="配置一键重写所用的本机大模型">模型设置</button>
      <button id="themeBtn" class="btn btn-sm" title="切换明暗主题">暗色</button>
    </div>
  </header>

  <div class="sub-nav-bar">
    <nav class="nav-tabs" aria-label="主视图切换">
      <button class="nav-tab active" data-tab="tree">目标树与进展</button>
      <button class="nav-tab" data-tab="rqs">RQ 全景矩阵 <span id="rqTotalBadge" class="badge-count blue">0</span></button>
      <button class="nav-tab" data-tab="compare">实验对比台 <span id="compareCountBadge" class="badge-count blue">0</span></button>
      <button class="nav-tab" data-tab="glossary">项目黑话词典</button>
    </nav>

    <div class="filter-right">
      <span style="font-size:12px;color:var(--ink-secondary)">正文显示：</span>
      <div class="segmented" id="textModeSeg">
        <button data-mode="plain" class="active">大白话版</button>
        <button data-mode="raw">Agent 原文</button>
        <button data-mode="both">双栏对照</button>
      </div>
    </div>
  </div>

  <div class="filter-bar">
    <div class="filter-left">
      <input id="searchInput" class="search-input" type="search" placeholder="搜索分目标、实验代号、PR案例、问题或指标…">
      <select id="statusFilter" class="filter-select">
        <option value="">全部状态</option>
        <option value="validated">有效主线</option>
        <option value="active">推进中</option>
        <option value="mixed">部分有效·有代价</option>
        <option value="falsified">已证伪/搁置</option>
        <option value="infra">数据集与基建</option>
      </select>
      <select id="splitFilter" class="filter-select">
        <option value="">全部数据集切片</option>
      </select>
      <select id="rqFilter" class="filter-select">
        <option value="">按关联 RQ 高亮…</option>
      </select>
      <button id="resetFilterBtn" class="btn btn-sm">重置</button>
    </div>
    <div id="filterSummaryHint" style="font-size:12px;color:var(--ink-tertiary);white-space:nowrap"></div>
  </div>

  <!-- View 1: Split Tree + Detail Workspace -->
  <main id="treeView" class="workspace">
    <section class="tree-pane">
      <div class="tree-toolbar">
        <div style="display:flex;gap:8px;align-items:center">
          <div class="segmented" id="leftModeSeg">
            <button data-left="svg" class="active">SVG 树图</button>
            <button data-left="outline">目录大纲</button>
          </div>
          <label style="display:inline-flex;align-items:center;gap:4px;cursor:pointer">
            <input type="checkbox" id="showExpNodesChk" checked> 展开实验节点与跨分支关系线
          </label>
        </div>
        <div id="zoomControls" style="display:flex;gap:4px;align-items:center">
          <button class="btn btn-sm" id="zoomOutBtn">−</button>
          <span id="zoomLabel" style="min-width:40px;text-align:center">100%</span>
          <button class="btn btn-sm" id="zoomInBtn">+</button>
          <button class="btn btn-sm" id="zoomFitBtn">重置</button>
        </div>
      </div>
      <div id="svgViewport" class="svg-viewport">
        <svg id="treeSvg" xmlns="http://www.w3.org/2000/svg"></svg>
      </div>
      <div id="outlineViewport" class="outline-viewport"></div>
    </section>

    <section id="detailPane" class="detail-pane"></section>
  </main>

  <!-- View 2: Global RQ Matrix -->
  <section id="rqsView" class="full-view"></section>

  <!-- View 3: Side-by-Side Experiment Comparison -->
  <section id="compareView" class="full-view"></section>

  <!-- View 4: Project Terminology Glossary -->
  <section id="glossaryView" class="full-view"></section>

  <!-- Reusable Modal -->
  <div id="modalBackdrop" class="modal-backdrop">
    <div class="modal-box">
      <div class="modal-head">
        <h3 id="modalTitle">详情</h3>
        <button id="modalCloseBtn" class="btn btn-sm">关闭 ✕</button>
      </div>
      <div id="modalBody" class="modal-body"></div>
      <div id="modalFoot" class="modal-foot"></div>
    </div>
  </div>

  <div id="toast" class="toast"></div>

  <!--__STANDALONE_PAYLOAD__-->

  <script>
    const STANDALONE = Boolean(window.__STANDALONE_DATA__);
    const GOAL_STATUS_LABELS = {
      active: "推进中", validated: "有效主线", mixed: "部分有效·有代价",
      falsified: "已证伪/搁置", infra: "数据集与基建"
    };
    const GOAL_STATUS_COLORS = {
      active: "#1A73E8", validated: "#1E8E3E", mixed: "#F9AB00",
      falsified: "#D93025", infra: "#007B83"
    };
    const EXP_STATUS_LABELS = {
      completed: "已完成评估", running: "正在运行/活跃",
      finding_warning: "暴露关键问题", falsified: "负结果/已搁置", prepared: "材料就绪未跑模型"
    };
    const EVIDENCE_LABELS = {
      sealed_run: "线上封存实跑 (Sealed)",
      offline_replay: "离线轨迹重放 (Offline Replay)",
      oracle_upper_bound: "白盒因果上界 (Oracle / S*)",
      prepared_only: "仅数据/材料就绪 (Prepared-Only)"
    };
    const RQ_STATUS_LABELS = {
      unanswered: "待验证", partial: "部分解答", answered: "已解答", revised: "结论已修正"
    };
    const RQ_STANCE_LABELS = {
      supports: "正向支撑", partially_supports: "有条件支撑",
      challenges: "暴露反例/挑战", inconclusive: "尚无显著差异"
    };
    const REL_LABELS = {
      evolves_from: "演进自", compares_baseline: "基线对照",
      reuses_data: "复用数据/轨迹", fixes_or_refutes: "修正/推翻", ablates: "消融对照"
    };
    const REL_COLORS = {
      evolves_from: "#1A73E8", compares_baseline: "#5F6368",
      reuses_data: "#007B83", fixes_or_refutes: "#D93025", ablates: "#8430CE"
    };
    const FIVE_ELEMENTS = [
      ["problem", "① 遇到了什么问题"],
      ["experiment", "② 进行了什么实验"],
      ["data_analyzed", "③ 分析了什么数据"],
      ["results", "④ 实验结果怎么样"],
      ["relations_prose", "⑤ 和其他实验关系怎么样"]
    ];

    const state = {
      projects: [],
      project: null,
      glossary: [],
      inbox: { items: [], active_processes: [] },
      providersStatus: { active_provider: "deepseek", providers: {} },
      selectedNodeId: null,
      focusedExpId: null,
      compareExpIds: [],
      activeTab: "tree",
      leftMode: "svg",
      textMode: "plain",
      showExpNodes: true,
      zoom: 1.0,
      filters: { q: "", status: "", split: "", rq: "" }
    };

    function esc(s) {
      return String(s ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    function toast(msg, ms = 3600) {
      const el = document.getElementById("toast");
      el.textContent = msg;
      el.classList.add("show");
      clearTimeout(toast._t);
      toast._t = setTimeout(() => el.classList.remove("show"), ms);
    }

    async function api(path, options = {}) {
      if (STANDALONE) throw new Error("当前为离线单文件 HTML 只读快照模式。");
      const opts = { ...options, headers: { "Content-Type": "application/json", ...(options.headers || {}) } };
      if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
      const res = await fetch(path, opts);
      const payload = await res.json().catch(() => ({ error: "HTTP " + res.status }));
      if (!res.ok) throw new Error(payload.error || ("请求失败 HTTP " + res.status));
      return payload;
    }

    function openModal(title, bodyHtml, footHtml = "") {
      document.getElementById("modalTitle").textContent = title;
      document.getElementById("modalBody").innerHTML = bodyHtml;
      document.getElementById("modalFoot").innerHTML = footHtml;
      document.getElementById("modalBackdrop").classList.add("open");
    }
    function closeModal() {
      document.getElementById("modalBackdrop").classList.remove("open");
    }

    function allRQs() {
      if (!state.project) return [];
      const out = [];
      for (const n of state.project.nodes) {
        for (const rq of (n.rqs || [])) out.push({ ...rq, node_title: n.title, node_code: n.code, node_id: n.id });
      }
      return out;
    }

    function renderDualText(dualObj) {
      const raw = (dualObj && dualObj.raw) || "";
      const plain = (dualObj && dualObj.plain) || "";
      if (state.textMode === "both") {
        return `<div class="dual-compare-grid">
          <div class="dual-col"><span class="dual-col-label">大白话通俗版</span>${esc(plain || "（尚未生成通俗重写版，可点击右上“一键大白话重写”）")}</div>
          <div class="dual-col"><span class="dual-col-label">Agent 严谨原文</span>${esc(raw || "（无原文）")}</div>
        </div>`;
      }
      if (state.textMode === "raw") {
        return `<div class="el-body">${esc(raw || plain || "—")}</div>`;
      }
      return `<div class="el-body">${esc(plain || raw || "—")}</div>`;
    }

    function matchesExpFilter(exp) {
      const f = state.filters;
      if (f.split && (exp.metrics?.denominator_key || "") !== f.split) return false;
      if (f.rq && !(exp.rq_bindings || []).some(b => b.rq_id === f.rq)) return false;
      if (f.q) {
        const hay = JSON.stringify(exp).toLowerCase();
        if (!hay.includes(f.q.toLowerCase())) return false;
      }
      return true;
    }

    function buildSubtreeMatchSet() {
      if (!state.project) return new Set();
      const f = state.filters;
      const hasFilter = Boolean(f.q || f.status || f.split || f.rq);
      if (!hasFilter) return new Set(state.project.nodes.map(n => n.id));

      const direct = new Set();
      for (const n of state.project.nodes) {
        let ok = true;
        if (f.status && n.status !== f.status) ok = false;
        if (f.rq && !(n.rqs || []).some(r => r.id === f.rq)) {
          const hasMatchingExp = state.project.experiments.some(e => e.node_id === n.id && matchesExpFilter(e));
          if (!hasMatchingExp) ok = false;
        }
        if (f.split) {
          const hasSplitExp = state.project.experiments.some(e => e.node_id === n.id && matchesExpFilter(e));
          if (!hasSplitExp) ok = false;
        }
        if (f.q) {
          const nodeHay = (n.title + " " + n.code + " " + n.hypothesis + " " + JSON.stringify(n.summary)).toLowerCase();
          const expHit = state.project.experiments.some(e => e.node_id === n.id && matchesExpFilter(e));
          if (!nodeHay.includes(f.q.toLowerCase()) && !expHit) ok = false;
        }
        if (ok) direct.add(n.id);
      }
      // Bubble up to ancestors so matched branches stay connected
      const parentMap = Object.fromEntries(state.project.nodes.map(n => [n.id, n.parent_id]));
      for (const id of Array.from(direct)) {
        let cur = parentMap[id];
        while (cur) { direct.add(cur); cur = parentMap[cur]; }
      }
      return direct;
    }

    function populateFilterOptions() {
      if (!state.project) return;
      const splits = new Map();
      for (const e of state.project.experiments) {
        const k = e.metrics?.denominator_key;
        if (k && k !== "unspecified" && !splits.has(k)) {
          splits.set(k, e.metrics.dataset_split || k);
        }
      }
      const splitSel = document.getElementById("splitFilter");
      const prevSplit = splitSel.value;
      splitSel.innerHTML = `<option value="">全部数据集切片 (${splits.size})</option>` +
        Array.from(splits.entries()).map(([k, label]) => `<option value="${esc(k)}">${esc(k)} · ${esc(label.slice(0, 26))}</option>`).join("");
      splitSel.value = splits.has(prevSplit) ? prevSplit : "";

      const rqs = allRQs();
      document.getElementById("rqTotalBadge").textContent = String(rqs.length);
      const rqSel = document.getElementById("rqFilter");
      const prevRq = rqSel.value;
      rqSel.innerHTML = `<option value="">按关联 RQ 筛选 (${rqs.length})…</option>` +
        rqs.map(r => `<option value="${esc(r.id)}">${esc(r.code)}: ${esc(r.question.slice(0, 30))}</option>`).join("");
      rqSel.value = rqs.some(r => r.id === prevRq) ? prevRq : "";
    }

    /* ==================== SVG Interactive Goal Tree ==================== */
    function renderTreePane() {
      if (!state.project) return;
      const matchedNodes = buildSubtreeMatchSet();
      const svgVp = document.getElementById("svgViewport");
      const outVp = document.getElementById("outlineViewport");
      document.getElementById("zoomControls").style.display = state.leftMode === "svg" ? "flex" : "none";

      if (state.leftMode === "outline") {
        svgVp.style.display = "none";
        outVp.style.display = "block";
        renderOutlineTree(outVp, matchedNodes);
        return;
      }
      svgVp.style.display = "block";
      outVp.style.display = "none";

      const nodes = state.project.nodes.slice().sort((a, b) => (a.order - b.order));
      const exps = state.project.experiments.slice().sort((a, b) => (a.order - b.order));
      const childrenMap = new Map();
      for (const n of nodes) {
        const k = n.parent_id || "__ROOT__";
        if (!childrenMap.has(k)) childrenMap.set(k, []);
        childrenMap.get(k).push({ kind: "goal", data: n });
      }
      if (state.showExpNodes) {
        for (const e of exps) {
          if (!childrenMap.has(e.node_id)) childrenMap.set(e.node_id, []);
          childrenMap.get(e.node_id).push({ kind: "exp", data: e });
        }
      }

      // Compute tidy depth-x & leaf-y layout
      const NODE_W = 246;
      const GOAL_H = 82;
      const EXP_W = 228;
      const EXP_H = 58;
      const COL_GAP = 66;
      const ROW_GAP = 16;

      let nextY = 28;
      const layout = new Map(); // key -> {x, y, w, h, kind, data}

      function place(item, depth) {
        const idKey = item.kind === "goal" ? `goal:${item.data.id}` : `exp:${item.data.id}`;
        const w = item.kind === "goal" ? NODE_W : EXP_W;
        const h = item.kind === "goal" ? GOAL_H : EXP_H;
        const x = 28 + depth * (NODE_W + COL_GAP);
        const kids = item.kind === "goal" ? (childrenMap.get(item.data.id) || []) : [];

        if (kids.length === 0) {
          const y = nextY;
          nextY += h + ROW_GAP;
          const box = { x, y, w, h, kind: item.kind, data: item.data, childrenKeys: [] };
          layout.set(idKey, box);
          return box;
        }
        const childBoxes = kids.map(k => place(k, depth + 1));
        const firstC = childBoxes[0];
        const lastC = childBoxes[childBoxes.length - 1];
        const centerY = (firstC.y + lastC.y + lastC.h) / 2;
        const y = Math.max(20, centerY - h / 2);
        const box = {
          x, y, w, h, kind: item.kind, data: item.data,
          childrenKeys: kids.map(k => (k.kind === "goal" ? `goal:${k.data.id}` : `exp:${k.data.id}`))
        };
        layout.set(idKey, box);
        return box;
      }

      const roots = childrenMap.get("__ROOT__") || [];
      for (const r of roots) place(r, 0);

      let maxX = 600, maxY = Math.max(400, nextY + 30);
      for (const b of layout.values()) {
        maxX = Math.max(maxX, b.x + b.w + 80);
        maxY = Math.max(maxY, b.y + b.h + 40);
      }

      // Build SVG elements
      const edgesHtml = [];
      for (const b of layout.values()) {
        for (const ck of b.childrenKeys) {
          const cb = layout.get(ck);
          if (!cb) continue;
          const x1 = b.x + b.w, y1 = b.y + b.h / 2;
          const x2 = cb.x, y2 = cb.y + cb.h / 2;
          const mx = (x1 + x2) / 2;
          edgesHtml.push(`<path class="svg-edge" d="M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}" />`);
        }
      }

      // Cross-experiment directed relation arcs (highlighted for selected node's experiments or focused experiment)
      const relArcsHtml = [];
      if (state.showExpNodes) {
        const activeExpIds = new Set(
          state.focusedExpId
            ? [state.focusedExpId]
            : exps.filter(e => e.node_id === state.selectedNodeId).map(e => e.id)
        );
        for (const e of exps) {
          for (const rel of (e.relations || [])) {
            const isRelevant = activeExpIds.has(e.id) || activeExpIds.has(rel.target_exp_id);
            if (!isRelevant) continue;
            const srcB = layout.get(`exp:${e.id}`);
            const dstB = layout.get(`exp:${rel.target_exp_id}`);
            if (!srcB || !dstB) continue;
            const sx = srcB.x + srcB.w / 2, sy = srcB.y + srcB.h;
            const dx = dstB.x + dstB.w / 2, dy = dstB.y;
            const curveX = Math.max(srcB.x + srcB.w, dstB.x + dstB.w) + 38;
            const color = REL_COLORS[rel.relation_type] || "#1A73E8";
            relArcsHtml.push(
              `<path class="svg-rel-edge" stroke="${color}" marker-end="url(#relArrow)"
                d="M ${srcB.x + srcB.w} ${srcB.y + srcB.h / 2} C ${curveX} ${sy}, ${curveX} ${dy}, ${dstB.x + dstB.w} ${dstB.y + dstB.h / 2}">
                <title>${esc(e.code)} → [${esc(REL_LABELS[rel.relation_type] || rel.relation_type)}] → ${esc(rel.target_exp_id)}: ${esc(rel.note)}</title>
              </path>`
            );
          }
        }
      }

      const nodesHtml = [];
      for (const [key, b] of layout.entries()) {
        if (b.kind === "goal") {
          const n = b.data;
          const isSel = n.id === state.selectedNodeId;
          const isDim = !matchedNodes.has(n.id);
          const color = GOAL_STATUS_COLORS[n.status] || "#1A73E8";
          const expCount = exps.filter(e => e.node_id === n.id).length;
          const rqCount = (n.rqs || []).length;
          const titleLine = n.title.length > 17 ? n.title.slice(0, 17) + "…" : n.title;
          const metricLine = (n.headline_metric || "点击查看分目标详情").slice(0, 30);
          nodesHtml.push(`
            <g class="svg-node-group ${isSel ? "selected" : ""} ${isDim ? "dimmed" : ""}"
               transform="translate(${b.x},${b.y})" data-goal-id="${esc(n.id)}">
              <title>${esc(n.code)} · ${esc(n.title)}\n${esc(n.headline_metric || "")}</title>
              <rect class="svg-node-rect" width="${b.w}" height="${b.h}" />
              <rect x="0" y="0" width="5" height="${b.h}" rx="3" fill="${color}" />
              <text x="14" y="21" font-size="11" font-weight="700" fill="${color}">${esc(n.code || "NODE")} · ${esc(GOAL_STATUS_LABELS[n.status] || n.status)}</text>
              <text x="${b.w - 10}" y="21" font-size="10.5" fill="var(--ink-tertiary)" text-anchor="end">${expCount ? expCount + " 实验" : ""}${rqCount ? (expCount ? " · " : "") + rqCount + " RQ" : ""}</text>
              <text x="14" y="44" font-size="13.2" font-weight="600" fill="var(--ink-primary)">${esc(titleLine)}</text>
              <text x="14" y="66" font-size="11" fill="var(--ink-secondary)">${esc(metricLine)}</text>
            </g>
          `);
        } else {
          const e = b.data;
          const isFocused = e.id === state.focusedExpId;
          const isDim = !matchesExpFilter(e);
          const f1Txt = e.metrics?.positive_macro_f1 != null ? `F1 ${e.metrics.positive_macro_f1}%` : (e.metrics?.sealed_completion || "").slice(0, 14);
          const shortTitle = e.title.length > 18 ? e.title.slice(0, 18) + "…" : e.title;
          nodesHtml.push(`
            <g class="svg-node-group ${isFocused ? "selected" : ""} ${isDim ? "dimmed" : ""}"
               transform="translate(${b.x},${b.y})" data-exp-id="${esc(e.id)}" data-parent-goal="${esc(e.node_id)}">
              <title>[实验] ${esc(e.code)} · ${esc(e.title)}\n${esc(e.metrics?.dataset_split || "")}</title>
              <rect class="svg-node-rect" width="${b.w}" height="${b.h}" stroke-dasharray="${e.evidence_level === "prepared_only" ? "4 2" : "none"}" />
              <circle cx="13" cy="18" r="4" fill="${e.status === "falsified" ? "#D93025" : (e.status === "running" ? "#1A73E8" : "#1E8E3E")}" />
              <text x="22" y="22" font-size="11" font-weight="600" fill="var(--ink-secondary)">${esc(e.code.slice(0, 18))}</text>
              <text x="${b.w - 9}" y="22" font-size="10.5" font-family="var(--font-mono)" font-weight="600" fill="var(--g-blue)" text-anchor="end">${esc(f1Txt)}</text>
              <text x="13" y="43" font-size="12" fill="var(--ink-primary)">${esc(shortTitle)}</text>
            </g>
          `);
        }
      }

      const svg = document.getElementById("treeSvg");
      svg.setAttribute("width", String(Math.round(maxX * state.zoom)));
      svg.setAttribute("height", String(Math.round(maxY * state.zoom)));
      svg.setAttribute("viewBox", `0 0 ${maxX} ${maxY}`);
      svg.innerHTML = `
        <defs>
          <marker id="relArrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M 0 0 L 8 4 L 0 8 z" fill="#1A73E8" />
          </marker>
        </defs>
        ${edgesHtml.join("")}
        ${relArcsHtml.join("")}
        ${nodesHtml.join("")}
      `;

      svg.querySelectorAll("[data-goal-id]").forEach(el => {
        el.addEventListener("click", () => {
          state.selectedNodeId = el.getAttribute("data-goal-id");
          state.focusedExpId = null;
          renderAll();
        });
      });
      svg.querySelectorAll("[data-exp-id]").forEach(el => {
        el.addEventListener("click", () => {
          state.selectedNodeId = el.getAttribute("data-parent-goal");
          state.focusedExpId = el.getAttribute("data-exp-id");
          renderAll();
          setTimeout(() => {
            const card = document.getElementById("exp-card-" + state.focusedExpId);
            if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
          }, 40);
        });
      });
    }

    function renderOutlineTree(container, matchedNodes) {
      const nodes = state.project.nodes.slice().sort((a, b) => a.order - b.order);
      const exps = state.project.experiments;
      const byParent = new Map();
      for (const n of nodes) {
        const k = n.parent_id || "__ROOT__";
        if (!byParent.has(k)) byParent.set(k, []);
        byParent.get(k).push(n);
      }
      const html = [];
      function walk(parentId, depth) {
        for (const n of (byParent.get(parentId) || [])) {
          const cnt = exps.filter(e => e.node_id === n.id).length;
          const isSel = n.id === state.selectedNodeId;
          const isDim = !matchedNodes.has(n.id);
          html.push(`
            <div class="outline-item ${isSel ? "selected" : ""} ${isDim ? "dimmed" : ""}"
                 style="padding-left:${10 + depth * 18}px" data-outline-id="${esc(n.id)}">
              <div style="min-width:0">
                <span class="chip chip-${esc(n.status)}" style="padding:1px 6px;font-size:11px">${esc(n.code || "•")}</span>
                <strong style="margin-left:4px;font-size:13px">${esc(n.title)}</strong>
              </div>
              <span style="font-size:11.5px;color:var(--ink-tertiary);flex-shrink:0">${cnt ? cnt + " 实验" : ""}</span>
            </div>
          `);
          walk(n.id, depth + 1);
        }
      }
      walk("__ROOT__", 0);
      container.innerHTML = html.join("");
      container.querySelectorAll("[data-outline-id]").forEach(el => {
        el.addEventListener("click", () => {
          state.selectedNodeId = el.getAttribute("data-outline-id");
          state.focusedExpId = null;
          renderAll();
        });
      });
    }

    /* ==================== Right Pane: Sub-goal & Experiment Details ==================== */
    function renderDetailPane() {
      const pane = document.getElementById("detailPane");
      if (!state.project) { pane.innerHTML = ""; return; }
      const nodeMap = new Map(state.project.nodes.map(n => [n.id, n]));
      const expMap = new Map(state.project.experiments.map(e => [e.id, e]));
      const rqMap = new Map(allRQs().map(r => [r.id, r]));

      const node = nodeMap.get(state.selectedNodeId) || state.project.nodes[0];
      if (!node) return;
      state.selectedNodeId = node.id;

      // Breadcrumb ancestors
      const crumbs = [];
      let cur = node;
      while (cur) { crumbs.unshift(cur); cur = cur.parent_id ? nodeMap.get(cur.parent_id) : null; }
      const childGoals = state.project.nodes.filter(n => n.parent_id === node.id).sort((a, b) => a.order - b.order);

      // Direct experiments + descendant summary count
      const directExps = state.project.experiments
        .filter(e => e.node_id === node.id)
        .sort((a, b) => a.order - b.order);

      // Also find incoming relations from other experiments pointing to experiments here
      const incomingMap = new Map();
      for (const other of state.project.experiments) {
        for (const rel of (other.relations || [])) {
          if (!incomingMap.has(rel.target_exp_id)) incomingMap.set(rel.target_exp_id, []);
          incomingMap.get(rel.target_exp_id).push({ from: other, ...rel });
        }
      }

      const childGoalCardsHtml = childGoals.length ? `
        <div class="section-heading">
          <h2>下属子分目标 (${childGoals.length})</h2>
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px;margin-bottom:16px">
          ${childGoals.map(cg => {
            const subCnt = state.project.experiments.filter(e => e.node_id === cg.id).length;
            return `<div class="surface-card" style="margin:0;padding:13px 15px;cursor:pointer" data-jump-node="${esc(cg.id)}">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
                <span class="chip chip-${esc(cg.status)}">${esc(cg.code)} · ${esc(GOAL_STATUS_LABELS[cg.status])}</span>
                <span style="font-size:12px;color:var(--ink-tertiary)">${subCnt} 项实验 →</span>
              </div>
              <div style="font-weight:600;margin-top:7px;font-size:14px">${esc(cg.title)}</div>
              ${cg.headline_metric ? `<div style="margin-top:5px;font-size:12px;color:var(--g-blue);font-family:var(--font-mono)">${esc(cg.headline_metric)}</div>` : ""}
            </div>`;
          }).join("")}
        </div>
      ` : "";

      // Collect descendant sub-goal RQs so parent branch nodes also show child RQ rollups
      const descendantRqs = [];
      const childQueue = [...childGoals];
      while (childQueue.length) {
        const cn = childQueue.shift();
        for (const crq of (cn.rqs || [])) descendantRqs.push({ ...crq, owner_code: cn.code, owner_title: cn.title, owner_id: cn.id });
        const grand = state.project.nodes.filter(x => x.parent_id === cn.id).sort((a, b) => a.order - b.order);
        childQueue.push(...grand);
      }

      const rqsHtml = `
        <div class="section-heading">
          <h2>本节点研究问题 RQ (${(node.rqs || []).length})</h2>
          ${!STANDALONE ? `<button class="btn btn-sm" id="addRqBtn">+ 新增 RQ</button>` : ""}
        </div>
        ${(node.rqs || []).length === 0
          ? `<div class="surface-card" style="padding:12px 16px;color:var(--ink-secondary);font-size:13px">本节点暂未单独定义子级 RQ（可点击右上角新增阶段 RQ）。</div>`
          : (node.rqs || []).map(rq => {
              const boundExps = state.project.experiments.filter(e => (e.rq_bindings || []).some(b => b.rq_id === rq.id));
              return `<div class="rq-item">
                <div class="rq-item-head">
                  <div>
                    <span class="chip chip-${esc(rq.status)}">${esc(rq.code)} · ${esc(RQ_STATUS_LABELS[rq.status] || rq.status)}</span>
                    <strong style="margin-left:6px;font-size:14px">${esc(rq.question)}</strong>
                  </div>
                  ${!STANDALONE ? `<button class="btn btn-sm" data-edit-rq="${esc(rq.id)}">编辑</button>` : ""}
                </div>
                <div class="rq-meta-grid">
                  <div><strong>验证判据：</strong>${esc(rq.criteria || "—")}</div>
                  <div><strong>当前结论：</strong>${esc(rq.conclusion || "—")}</div>
                  <div><strong>决策指导：</strong>${esc(rq.decision_impact || "—")}</div>
                </div>
                ${boundExps.length ? `<div class="relations-bar">${boundExps.map(be =>
                  `<button class="rel-pill" data-jump-exp="${esc(be.id)}">支撑实验: ${esc(be.code)}</button>`
                ).join("")}</div>` : ""}
              </div>`;
            }).join("")}
        ${descendantRqs.length ? `
          <details class="surface-card" style="padding:12px 16px;margin-top:8px">
            <summary style="cursor:pointer;font-weight:600;font-size:13.5px;color:var(--ink-secondary)">
              查看下属子分目标细化 RQ 汇总（共 ${descendantRqs.length} 项）
            </summary>
            <div style="display:grid;gap:8px;margin-top:10px">
              ${descendantRqs.map(drq => `
                <div style="padding:9px 12px;border:1px solid var(--border);border-radius:7px;background:var(--bg-canvas)">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                    <div>
                      <span class="chip chip-${esc(drq.status)}">${esc(drq.code)} · ${esc(RQ_STATUS_LABELS[drq.status] || drq.status)}</span>
                      <strong style="margin-left:6px;font-size:13.2px">${esc(drq.question)}</strong>
                    </div>
                    <button class="btn btn-sm" data-jump-node="${esc(drq.owner_id)}">${esc(drq.owner_code)} →</button>
                  </div>
                  <div style="font-size:12.5px;color:var(--ink-secondary);margin-top:5px"><strong>结论：</strong>${esc(drq.conclusion || "—")}</div>
                </div>
              `).join("")}
            </div>
          </details>
        ` : ""}
      `;

      const expsHtml = `
        <div class="section-heading">
          <h2>实验演进与五要素记录 (${directExps.length})</h2>
          ${!STANDALONE ? `<button class="btn btn-primary btn-sm" id="addExpBtn">+ 新增实验卡</button>` : ""}
        </div>
        ${directExps.length === 0
          ? `<div class="surface-card" style="color:var(--ink-secondary)">本节点为父级汇总分目标，具体实验卡挂载在上方下属子分目标中（你也可以直接在此节点新增实验卡）。</div>`
          : directExps.map(exp => {
              const m = exp.metrics || {};
              const inCompare = state.compareExpIds.includes(exp.id);
              const allWarnings = FIVE_ELEMENTS.flatMap(([k]) => (exp[k]?.numeric_warnings || []));
              const incoming = incomingMap.get(exp.id) || [];
              const live = exp.live_scan_meta || {};

              return `<article id="exp-card-${esc(exp.id)}" class="exp-card ${state.focusedExpId === exp.id ? "focused" : ""}">
                <div class="exp-head">
                  <div style="min-width:0;flex:1">
                    <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center">
                      <span class="chip chip-${esc(exp.status)}">${esc(exp.code)} · ${esc(EXP_STATUS_LABELS[exp.status] || exp.status)}</span>
                      <span class="chip chip-${esc(exp.evidence_level)}">${esc(EVIDENCE_LABELS[exp.evidence_level] || exp.evidence_level)}</span>
                      ${exp.date ? `<span style="font-size:12px;color:var(--ink-tertiary)">${esc(exp.date)}</span>` : ""}
                      ${(exp.models || []).map(mod => `<span class="chip" style="background:var(--bg-subtle);color:var(--ink-secondary)">${esc(mod)}</span>`).join("")}
                      ${live.activity_badge ? `<span class="chip chip-active" title="${esc(live.latest_highlight || "")}">⚡ ${esc(live.activity_badge)}</span>` : ""}
                    </div>
                    <h3 class="exp-title">${esc(exp.title)}</h3>
                  </div>
                  <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
                    <button class="btn btn-sm ${inCompare ? "btn-tonal" : ""}" data-toggle-compare="${esc(exp.id)}">
                      ${inCompare ? "✓ 已在对比台" : "+ 加入对比"}
                    </button>
                    ${!STANDALONE ? `<button class="btn btn-tonal btn-sm" data-rewrite-exp="${esc(exp.id)}">✨ 一键大白话重写</button>` : ""}
                    ${!STANDALONE ? `<button class="btn btn-sm" data-edit-exp="${esc(exp.id)}">编辑</button>` : ""}
                  </div>
                </div>

                <div class="metrics-strip">
                  <div class="metric-tile">
                    <div class="m-label">数据集与分母</div>
                    <div class="m-val" style="font-size:12.5px">${esc(m.dataset_split || "—")}</div>
                    <div class="m-sub">分母键: ${esc(m.denominator_key || "unspecified")}</div>
                  </div>
                  <div class="metric-tile">
                    <div class="m-label">正例定位指标</div>
                    <div class="m-val">${m.positive_macro_f1 != null ? `Macro F1: ${m.positive_macro_f1}%` : esc(m.sealed_completion || "—")}</div>
                    <div class="m-sub">${[
                      m.positive_micro_f1 != null ? `Micro ${m.positive_micro_f1}%` : "",
                      m.positive_precision != null ? `P ${m.positive_precision}%` : "",
                      m.positive_recall != null ? `R ${m.positive_recall}%` : "",
                      m.empty_pred_rate && m.empty_pred_rate !== "—" ? `空卷 ${m.empty_pred_rate}` : ""
                    ].filter(Boolean).join(" · ") || esc(m.sealed_completion || "")}</div>
                  </div>
                  <div class="metric-tile">
                    <div class="m-label">正式负例安全护栏</div>
                    <div class="m-val">${esc(m.negative_clean_empty || "—")}</div>
                    <div class="m-sub">${m.negative_fp_methods != null ? `负例误报方法 FP = ${m.negative_fp_methods}` : "无单独负例分母"}</div>
                  </div>
                  <div class="metric-tile">
                    <div class="m-label">成本 / 唤醒与统计检验</div>
                    <div class="m-val" style="font-size:12.5px">${esc(m.cost_or_wakeups || "—")}</div>
                    <div class="m-sub">${esc(m.stat_significance || "—")}</div>
                  </div>
                </div>

                ${Object.keys(m.extra || {}).length ? `
                  <div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px">
                    ${Object.entries(m.extra).map(([ek, ev]) =>
                      `<span class="chip" style="background:var(--bg-subtle);color:var(--ink-primary);font-family:var(--font-mono)">${esc(ek)}: ${esc(ev)}</span>`
                    ).join("")}
                  </div>
                ` : ""}

                ${allWarnings.length ? `<div class="warning-banner">⚠️ 数字一致性提醒：${esc(allWarnings.join(" "))}</div>` : ""}

                <div class="five-elements">
                  ${FIVE_ELEMENTS.map(([key, label]) => {
                    const d = exp[key] || {};
                    const metaTag = (state.textMode !== "raw" && d.plain && d.rewrite_model)
                      ? `<span style="font-weight:400;color:var(--ink-tertiary);font-size:11px">${esc(d.rewrite_model)}</span>`
                      : "";
                    return `<div class="el-row">
                      <div class="el-label"><span>${esc(label)}</span>${metaTag}</div>
                      ${renderDualText(d)}
                    </div>`;
                  }).join("")}
                </div>

                ${((exp.relations || []).length || incoming.length) ? `
                  <div class="relations-bar">
                    <span style="font-size:12px;font-weight:600;color:var(--ink-secondary)">实验因果边：</span>
                    ${(exp.relations || []).map(rel => {
                      const target = expMap.get(rel.target_exp_id);
                      return `<button class="rel-pill" data-jump-exp="${esc(rel.target_exp_id)}" title="${esc(rel.note)}">
                        ${esc(REL_LABELS[rel.relation_type] || rel.relation_type)} → <strong>${esc(target ? target.code : rel.target_exp_id)}</strong>
                      </button>
                      <button class="btn btn-sm" style="height:24px;font-size:11px" data-pair-compare="${esc(exp.id)},${esc(rel.target_exp_id)}">并排比</button>`;
                    }).join("")}
                    ${incoming.map(inc => `
                      <button class="rel-pill" data-jump-exp="${esc(inc.from.id)}" title="${esc(inc.note)}" style="border-style:dashed">
                        ← 被 <strong>${esc(inc.from.code)}</strong> ${esc(REL_LABELS[inc.relation_type] || inc.relation_type)}
                      </button>
                    `).join("")}
                  </div>
                ` : ""}

                ${(exp.rq_bindings || []).length ? `
                  <div class="rq-bindings-section">
                    <div class="rq-bindings-title">回答 RQ（共 ${exp.rq_bindings.length} 项，点击标签可跳转对应研究问题节点）：</div>
                    <div class="rq-bindings-list">
                      ${exp.rq_bindings.map(b => {
                        const rq = rqMap.get(b.rq_id);
                        const jumpAttr = rq?.node_id ? `data-jump-node="${esc(rq.node_id)}"` : "";
                        return `<div class="rq-binding-card">
                          <button type="button" class="chip chip-${esc(b.stance)} rq-binding-badge" ${jumpAttr} title="点击跳转到 ${esc(rq ? rq.code : b.rq_id)} 所在分目标">
                            ${esc(rq ? rq.code : b.rq_id)} · ${esc(RQ_STANCE_LABELS[b.stance] || b.stance)}
                          </button>
                          <div class="rq-binding-content">
                            ${rq?.question ? `<span class="rq-binding-question">问题：${esc(rq.question)}</span>` : ""}
                            <span>${esc(b.evidence || "—")}</span>
                          </div>
                        </div>`;
                      }).join("")}
                    </div>
                  </div>
                ` : ""}

                ${(exp.artifacts || []).length ? `
                  <div class="artifacts-bar">
                    <span style="font-size:12px;font-weight:600;color:var(--ink-secondary)">关联源码与产物：</span>
                    ${exp.artifacts.map(art =>
                      `<button class="art-pill" data-preview-path="${esc(art.path)}" title="${esc(art.path)}">📄 ${esc(art.label)}</button>`
                    ).join("")}
                  </div>
                ` : ""}
              </article>`;
            }).join("")}
      `;

      pane.innerHTML = `
        <div class="surface-card">
          <div class="breadcrumb">
            ${crumbs.map((c, idx) =>
              idx < crumbs.length - 1
                ? `<button data-jump-node="${esc(c.id)}">${esc(c.code)} ${esc(c.title)}</button><span>›</span>`
                : `<span><strong>${esc(c.code)}</strong></span>`
            ).join("")}
          </div>
          <div class="node-header">
            <div style="flex:1;min-width:240px">
              <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
                <span class="chip chip-${esc(node.status)}">${esc(node.code)} · ${esc(GOAL_STATUS_LABELS[node.status] || node.status)}</span>
                ${node.headline_metric ? `<span class="chip" style="background:var(--g-blue-soft);color:var(--g-blue);font-family:var(--font-mono)">${esc(node.headline_metric)}</span>` : ""}
                ${(node.tags || []).map(t => `<span class="chip" style="background:var(--bg-subtle);color:var(--ink-secondary)">#${esc(t)}</span>`).join("")}
              </div>
              <h1 class="node-title">${esc(node.title)}</h1>
            </div>
            ${!STANDALONE ? `
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                <button class="btn btn-tonal btn-sm" id="synthesizeNodeBtn">✨ 一键汇总本分支进展</button>
                <button class="btn btn-sm" id="addChildNodeBtn">+ 子分目标</button>
                <button class="btn btn-sm" id="editNodeBtn">编辑分目标</button>
              </div>
            ` : ""}
          </div>
          ${node.hypothesis ? `<div class="hypothesis-box"><strong>核心假设 / 目标定位：</strong>${esc(node.hypothesis)}</div>` : ""}
          <div style="margin-top:12px">
            <div style="font-size:12px;font-weight:600;color:var(--ink-secondary);margin-bottom:4px">阶段进展与当前卡点小结：</div>
            ${renderDualText(node.summary)}
          </div>
        </div>

        ${childGoalCardsHtml}
        ${rqsHtml}
        ${expsHtml}
      `;

      // Bind Detail Pane Events
      pane.querySelectorAll("[data-jump-node]").forEach(btn => {
        btn.addEventListener("click", () => {
          state.selectedNodeId = btn.getAttribute("data-jump-node");
          state.focusedExpId = null;
          renderAll();
        });
      });
      pane.querySelectorAll("[data-jump-exp]").forEach(btn => {
        btn.addEventListener("click", () => {
          const targetId = btn.getAttribute("data-jump-exp");
          const targetExp = expMap.get(targetId);
          if (targetExp) {
            state.selectedNodeId = targetExp.node_id;
            state.focusedExpId = targetExp.id;
            renderAll();
            setTimeout(() => document.getElementById("exp-card-" + targetId)?.scrollIntoView({ behavior: "smooth" }), 40);
          }
        });
      });
      pane.querySelectorAll("[data-pair-compare]").forEach(btn => {
        btn.addEventListener("click", () => {
          const ids = btn.getAttribute("data-pair-compare").split(",");
          for (const id of ids) if (!state.compareExpIds.includes(id)) state.compareExpIds.push(id);
          state.compareExpIds = state.compareExpIds.slice(-4);
          switchTab("compare");
        });
      });
      pane.querySelectorAll("[data-toggle-compare]").forEach(btn => {
        btn.addEventListener("click", () => {
          const id = btn.getAttribute("data-toggle-compare");
          if (state.compareExpIds.includes(id)) {
            state.compareExpIds = state.compareExpIds.filter(x => x !== id);
          } else {
            if (state.compareExpIds.length >= 4) state.compareExpIds.shift();
            state.compareExpIds.push(id);
          }
          renderAll();
        });
      });
      pane.querySelectorAll("[data-preview-path]").forEach(btn => {
        btn.addEventListener("click", () => openArtifactPreviewModal(btn.getAttribute("data-preview-path")));
      });
      pane.querySelectorAll("[data-rewrite-exp]").forEach(btn => {
        btn.addEventListener("click", () => openRewriteExpModal(btn.getAttribute("data-rewrite-exp")));
      });
      pane.querySelectorAll("[data-edit-exp]").forEach(btn => {
        btn.addEventListener("click", () => openEditExpModal(expMap.get(btn.getAttribute("data-edit-exp"))));
      });
      pane.querySelectorAll("[data-edit-rq]").forEach(btn => {
        btn.addEventListener("click", () => {
          const rq = (node.rqs || []).find(r => r.id === btn.getAttribute("data-edit-rq"));
          if (rq) openRqModal(node, rq);
        });
      });

      document.getElementById("editNodeBtn")?.addEventListener("click", () => openNodeModal(node, null));
      document.getElementById("addChildNodeBtn")?.addEventListener("click", () => openNodeModal(null, node.id));
      document.getElementById("addRqBtn")?.addEventListener("click", () => openRqModal(node, null));
      document.getElementById("addExpBtn")?.addEventListener("click", () => openEditExpModal(null, node.id));
      document.getElementById("synthesizeNodeBtn")?.addEventListener("click", () => openSynthesizeNodeModal(node));
    }

    /* ==================== View 2: Global RQ Matrix ==================== */
    function renderRqsView() {
      const container = document.getElementById("rqsView");
      if (!state.project) return;
      const rqs = allRQs();
      container.innerHTML = `
        <div class="surface-card">
          <h2 style="margin:0 0 6px">RQ 全景解答矩阵 · ${esc(state.project.title)}</h2>
          <p style="margin:0;color:var(--ink-secondary)">汇总总目标与各阶段分目标的全部研究问题（共 ${rqs.length} 项），直观核查判据、结论演进、支撑/反例实验与证据缺口。</p>
        </div>
        <table class="data-table">
          <thead>
            <tr>
              <th style="width:120px">RQ 编号与状态</th>
              <th style="width:160px">所属目标节点</th>
              <th style="width:24%">研究问题与验证判据</th>
              <th style="width:28%">当前结论与下一步决策</th>
              <th>绑定实验证据（点击跳转）</th>
            </tr>
          </thead>
          <tbody>
            ${rqs.map(rq => {
              const bound = state.project.experiments.filter(e => (e.rq_bindings || []).some(b => b.rq_id === rq.id));
              return `<tr>
                <td>
                  <div style="font-weight:700;font-size:14px">${esc(rq.code)}</div>
                  <span class="chip chip-${esc(rq.status)}" style="margin-top:5px">${esc(RQ_STATUS_LABELS[rq.status] || rq.status)}</span>
                </td>
                <td>
                  <button class="btn btn-sm" data-rq-jump-node="${esc(rq.node_id)}">${esc(rq.node_code)} · ${esc(rq.node_title.slice(0, 14))}</button>
                </td>
                <td>
                  <div style="font-weight:600;margin-bottom:6px">${esc(rq.question)}</div>
                  <div style="font-size:12px;color:var(--ink-secondary)"><strong>判据：</strong>${esc(rq.criteria || "—")}</div>
                </td>
                <td>
                  <div style="margin-bottom:6px">${esc(rq.conclusion || "尚待实验回答")}</div>
                  <div style="font-size:12px;color:var(--g-blue)"><strong>决策：</strong>${esc(rq.decision_impact || "—")}</div>
                </td>
                <td>
                  ${bound.length === 0
                    ? `<span class="chip chip-finding_warning">⚠️ 尚无绑定实验证据</span>`
                    : bound.map(e => {
                        const b = e.rq_bindings.find(x => x.rq_id === rq.id);
                        return `<div style="margin-bottom:7px">
                          <button class="rel-pill" data-rq-jump-exp="${esc(e.id)}"><strong>${esc(e.code)}</strong> · ${esc(RQ_STANCE_LABELS[b.stance] || b.stance)}</button>
                          <div style="font-size:12px;color:var(--ink-secondary);margin-top:2px">${esc(b.evidence)}</div>
                        </div>`;
                      }).join("")}
                </td>
              </tr>`;
            }).join("")}
          </tbody>
        </table>
      `;
      container.querySelectorAll("[data-rq-jump-node]").forEach(b => {
        b.addEventListener("click", () => {
          state.selectedNodeId = b.getAttribute("data-rq-jump-node");
          switchTab("tree");
        });
      });
      container.querySelectorAll("[data-rq-jump-exp]").forEach(b => {
        b.addEventListener("click", () => {
          const eid = b.getAttribute("data-rq-jump-exp");
          const exp = state.project.experiments.find(x => x.id === eid);
          if (exp) {
            state.selectedNodeId = exp.node_id;
            state.focusedExpId = exp.id;
            switchTab("tree");
            setTimeout(() => document.getElementById("exp-card-" + eid)?.scrollIntoView({ behavior: "smooth" }), 50);
          }
        });
      });
    }

    /* ==================== View 3: Multi-Experiment Side-by-Side Comparison ==================== */
    function renderCompareView() {
      const container = document.getElementById("compareView");
      if (!state.project) return;
      const expMap = new Map(state.project.experiments.map(e => [e.id, e]));
      const selected = state.compareExpIds.map(id => expMap.get(id)).filter(Boolean);

      const pickerOptions = state.project.experiments
        .filter(e => !state.compareExpIds.includes(e.id))
        .map(e => `<option value="${esc(e.id)}">${esc(e.code)} · ${esc(e.title)} (${esc(e.metrics?.denominator_key || "")})</option>`)
        .join("");

      if (selected.length === 0) {
        container.innerHTML = `
          <div class="surface-card">
            <h2 style="margin:0 0 8px">多实验并排对比台</h2>
            <p style="color:var(--ink-secondary)">从实验卡片点击“+ 加入对比”或“并排比”，也可在下方直接挑选 2～4 个实验同屏核对五要素、正负例指标 Δ 与分母一致性：</p>
            <div style="display:flex;gap:8px;max-width:520px">
              <select id="compareAddSel" class="filter-select" style="max-width:none;flex:1"><option value="">选择要加入对比的实验…</option>${pickerOptions}</select>
            </div>
          </div>`;
        document.getElementById("compareAddSel")?.addEventListener("change", ev => {
          if (ev.target.value) { state.compareExpIds.push(ev.target.value); renderAll(); }
        });
        return;
      }

      const denomSet = new Set(selected.map(e => e.metrics?.denominator_key || "unspecified"));
      const evSet = new Set(selected.map(e => e.evidence_level));
      const baseF1 = selected[0].metrics?.positive_macro_f1;
      const mismatchWarn = (denomSet.size > 1 || evSet.size > 1) ? `
        <div class="warning-banner" style="margin-bottom:14px">
          ⚠️ <strong>防误比黄灯提示：</strong>当前并排的实验跨越了不同的${denomSet.size > 1 ? `数据集分母 (${Array.from(denomSet).join(" vs ")})` : ""}${denomSet.size > 1 && evSet.size > 1 ? " 且具有不同的" : ""}${evSet.size > 1 ? `证据等级 (${Array.from(evSet).map(x => EVIDENCE_LABELS[x] || x).join(" vs ")})` : ""}，请勿直接将异分母或白盒上界/离线重放与线上盲测分数简单相减！
        </div>` : "";

      container.innerHTML = `
        <div class="surface-card" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px">
          <div>
            <h2 style="margin:0">多实验并排对比台（以左一列 ${esc(selected[0].code)} 为参照列）</h2>
          </div>
          <div style="display:flex;gap:8px;align-items:center">
            <select id="compareAddSel" class="filter-select" style="max-width:260px"><option value="">+ 再加一个对照实验…</option>${pickerOptions}</select>
            <button class="btn btn-sm" id="clearCompareBtn">清空对比台</button>
          </div>
        </div>
        ${mismatchWarn}
        <table class="data-table">
          <thead>
            <tr>
              <th style="width:150px">对比维度</th>
              ${selected.map((e, idx) => `
                <th>
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
                    <span class="chip chip-${esc(e.evidence_level)}">${esc(EVIDENCE_LABELS[e.evidence_level])}</span>
                    <button class="btn btn-sm" data-rm-compare="${esc(e.id)}">移除</button>
                  </div>
                  <div style="font-size:14.5px;color:var(--ink-primary);margin-top:6px">${idx === 0 ? "【参照】" : ""}${esc(e.code)} · ${esc(e.title)}</div>
                </th>
              `).join("")}
            </tr>
          </thead>
          <tbody>
            <tr>
              <th>数据集与分母</th>
              ${selected.map(e => `<td style="font-family:var(--font-mono)">${esc(e.metrics?.dataset_split)}<br><small style="color:var(--ink-tertiary)">key=${esc(e.metrics?.denominator_key)}</small></td>`).join("")}
            </tr>
            <tr>
              <th>正例 Macro F1 (及同分母 Δ)</th>
              ${selected.map((e, idx) => {
                const f1 = e.metrics?.positive_macro_f1;
                let deltaHtml = "";
                if (idx > 0 && f1 != null && baseF1 != null && e.metrics?.denominator_key === selected[0].metrics?.denominator_key) {
                  const d = (f1 - baseF1).toFixed(2);
                  const sign = d >= 0 ? "+" : "";
                  const col = d >= 0 ? "var(--g-green)" : "var(--g-red)";
                  deltaHtml = ` <span style="color:${col};font-weight:700">(${sign}${d} pp)</span>`;
                }
                return `<td style="font-family:var(--font-mono);font-size:14px"><strong>${f1 != null ? f1 + "%" : "—"}</strong>${deltaHtml}</td>`;
              }).join("")}
            </tr>
            <tr>
              <th>正式负例留空 / FP</th>
              ${selected.map(e => `<td style="font-family:var(--font-mono)">${esc(e.metrics?.negative_clean_empty)} ${e.metrics?.negative_fp_methods != null ? `(FP=${e.metrics.negative_fp_methods})` : ""}</td>`).join("")}
            </tr>
            <tr>
              <th>成本 / 唤醒 / p 值</th>
              ${selected.map(e => `<td><div>${esc(e.metrics?.cost_or_wakeups)}</div><div style="font-size:12px;color:var(--g-blue);margin-top:3px">${esc(e.metrics?.stat_significance)}</div></td>`).join("")}
            </tr>
            ${FIVE_ELEMENTS.map(([key, label]) => `
              <tr>
                <th>${esc(label)}</th>
                ${selected.map(e => `<td style="white-space:pre-wrap">${esc((state.textMode === "raw" ? e[key]?.raw : (e[key]?.plain || e[key]?.raw)) || "—")}</td>`).join("")}
              </tr>
            `).join("")}
          </tbody>
        </table>
      `;
      document.getElementById("compareAddSel")?.addEventListener("change", ev => {
        if (ev.target.value) {
          if (state.compareExpIds.length >= 4) state.compareExpIds.shift();
          state.compareExpIds.push(ev.target.value);
          renderAll();
        }
      });
      document.getElementById("clearCompareBtn")?.addEventListener("click", () => {
        state.compareExpIds = [];
        renderAll();
      });
      container.querySelectorAll("[data-rm-compare]").forEach(b => {
        b.addEventListener("click", () => {
          state.compareExpIds = state.compareExpIds.filter(x => x !== b.getAttribute("data-rm-compare"));
          renderAll();
        });
      });
    }

    /* ==================== View 4: Project Terminology Glossary ==================== */
    function renderGlossaryView() {
      const container = document.getElementById("glossaryView");
      container.innerHTML = `
        <div class="surface-card" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px">
          <div>
            <h2 style="margin:0 0 4px">NLPU 项目黑话与内部代号词典（共 ${state.glossary.length} 条）</h2>
            <p style="margin:0;color:var(--ink-secondary)">每次执行“一键大白话重写”或“报告自动拆解”时，系统会自动将命中词条注入提示词，严防大模型瞎猜内部缩写。</p>
          </div>
          ${!STANDALONE ? `<button class="btn btn-primary" id="addTermBtn">+ 新增词条</button>` : ""}
        </div>
        <table class="data-table">
          <thead>
            <tr>
              <th style="width:220px">内部代号 / 术语</th>
              <th style="width:130px">分类</th>
              <th>大白话准确释义</th>
              ${!STANDALONE ? `<th style="width:90px">操作</th>` : ""}
            </tr>
          </thead>
          <tbody>
            ${state.glossary.map((item, idx) => `
              <tr>
                <td style="font-family:var(--font-mono);font-weight:600;color:var(--g-blue)">${esc(item.term)}</td>
                <td><span class="chip" style="background:var(--bg-subtle)">${esc(item.category)}</span></td>
                <td>${esc(item.plain_meaning)}</td>
                ${!STANDALONE ? `<td><button class="btn btn-sm" data-del-term="${idx}">删除</button></td>` : ""}
              </tr>
            `).join("")}
          </tbody>
        </table>
      `;
      document.getElementById("addTermBtn")?.addEventListener("click", () => {
        openModal(
          "新增项目黑话 / 代号释义",
          `<div class="form-field"><label>内部代号 / 缩写（如 C1 / E-N / Mode-B）</label><input id="fTerm"></div>
           <div class="form-field"><label>分类</label><input id="fCat" value="实验代号"></div>
           <div class="form-field"><label>大白话释义</label><textarea id="fMean" placeholder="用一句直白的话说清它到底是什么、防什么坑"></textarea></div>`,
          `<button class="btn btn-primary" id="saveTermConfirm">保存词条</button>`
        );
        document.getElementById("saveTermConfirm").onclick = async () => {
          const term = document.getElementById("fTerm").value.trim();
          const category = document.getElementById("fCat").value.trim();
          const plain_meaning = document.getElementById("fMean").value.trim();
          if (!term || !plain_meaning) return toast("请填写术语和释义");
          const next = [{ term, category, plain_meaning }, ...state.glossary];
          const res = await api("/api/glossary", { method: "PUT", body: { terms: next } });
          state.glossary = res.terms;
          closeModal();
          renderAll();
          toast("已加入项目词典");
        };
      });
      container.querySelectorAll("[data-del-term]").forEach(btn => {
        btn.addEventListener("click", async () => {
          const idx = Number(btn.getAttribute("data-del-term"));
          const next = state.glossary.filter((_, i) => i !== idx);
          const res = await api("/api/glossary", { method: "PUT", body: { terms: next } });
          state.glossary = res.terms;
          renderAll();
        });
      });
    }

    /* ==================== Modals: Scan Inbox, Rewrite, Decompose, Artifact Preview, CRUD ==================== */
    async function triggerLiveScanAndOpenInbox() {
      const btn = document.getElementById("scanBtn");
      btn.disabled = true;
      toast("正在扫描 Git worktrees、/data2 实验账本、分析目录与活跃进程…");
      try {
        const scanRes = await api("/api/scan", { method: "POST", body: { project_id: state.project.project_id } });
        await reloadCurrentProject(false);
        openInboxModal(scanRes);
      } catch (err) {
        toast("扫描失败: " + err.message);
      } finally {
        btn.disabled = false;
      }
    }

    function openInboxModal(scanSummary) {
      const pending = (state.inbox.items || []).filter(i => i.status === "pending");
      const procs = state.inbox.active_processes || [];
      const nodeOptions = state.project.nodes.map(n => `<option value="${esc(n.id)}">${esc(n.code)} · ${esc(n.title)}</option>`).join("");
      const updatedCount = scanSummary?.updated_in_tree_count ?? 0;

      const batchToolbarHtml = pending.length > 0 ? `
        <div class="surface-card" style="padding:11px 14px;margin-bottom:12px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;background:var(--g-blue-soft);border-color:var(--g-blue)">
          <label style="display:inline-flex;align-items:center;gap:7px;font-weight:600;cursor:pointer">
            <input type="checkbox" id="inboxSelectAllChk" checked style="width:16px;height:16px">
            <span>全选待归档条目（可在每行下拉框微调目标节点后一键批量入树）</span>
          </label>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <button class="btn btn-sm" id="batchIgnoreSelectedBtn">批量忽略所选</button>
            <button class="btn btn-primary" id="batchAdoptTopBtn">✅ 一键采纳挂入目标树 (${pending.length} 项)</button>
          </div>
        </div>
      ` : "";

      openModal(
        `📡 最新实验进展扫描中心（更新已入树 ${updatedCount} 项 · 待归档 ${pending.length} 项）`,
        `
        ${procs.length ? `
          <div class="surface-card" style="padding:12px 14px;border-color:var(--g-blue)">
            <div style="font-weight:600;color:var(--g-blue);margin-bottom:6px">🟢 检测到正在运行的实验进程 / 容器 (${procs.length})</div>
            ${procs.map(p => `<div style="font-family:var(--font-mono);font-size:12px;margin-bottom:4px">[${esc(p.kind)}] ${esc(p.id)} (${esc(p.elapsed_sec)}): ${esc(p.command)}</div>`).join("")}
          </div>
        ` : `<div style="font-size:12.5px;color:var(--ink-secondary);margin-bottom:12px">当前本机无活跃实验 runner 进程；已入树关联路径的时间戳与 TSV 摘要已自动同步。</div>`}

        ${batchToolbarHtml}

        <div id="inboxListContainer">
        ${pending.length === 0
          ? `<div class="surface-card" style="color:var(--ink-secondary)">🎉 所有近期活跃实验目录、worktree 和报告均已归档入树！</div>`
          : pending.map(item => `
            <div class="surface-card" style="padding:14px 16px;margin-bottom:10px" data-inbox-row="${esc(item.id)}">
              <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap">
                <div style="display:flex;align-items:flex-start;gap:10px;min-width:0;flex:1">
                  <input type="checkbox" class="inbox-row-chk" data-chk-id="${esc(item.id)}" checked style="width:16px;height:16px;margin-top:3px;flex-shrink:0;cursor:pointer">
                  <div style="min-width:0">
                    <span class="chip chip-active">${esc(item.source_type)}</span>
                    <span class="chip" style="background:var(--bg-subtle)">${esc(item.activity_badge)}</span>
                    <div style="font-weight:600;font-size:14.5px;margin-top:6px">${esc(item.title)}</div>
                    <div style="font-family:var(--font-mono);font-size:11.5px;color:var(--ink-tertiary);margin-top:2px;overflow-wrap:anywhere">${esc(item.source_path)}</div>
                  </div>
                </div>
                <button class="btn btn-sm" data-preview-inbox="${esc(item.source_path)}">预览原文件</button>
              </div>
              <div style="margin-top:8px;padding-left:26px;font-size:13px;color:var(--ink-secondary)">${esc(item.extracted_summary)}</div>
              <div style="display:flex;gap:8px;align-items:center;margin-top:10px;padding-left:26px;flex-wrap:wrap">
                <span style="font-size:12px;font-weight:600">挂入分目标：</span>
                <select class="filter-select" data-adopt-target="${esc(item.id)}" style="max-width:300px">${nodeOptions}</select>
                <button class="btn btn-tonal btn-sm" data-adopt-id="${esc(item.id)}">单项采纳入树</button>
                <button class="btn btn-sm" data-ignore-id="${esc(item.id)}">忽略此路径</button>
              </div>
            </div>
          `).join("")}
        </div>
        `,
        `${pending.length > 0 ? `<button class="btn btn-primary" id="batchAdoptFootBtn">✅ 一键采纳挂入目标树 (${pending.length} 项)</button>` : ""}
         <button class="btn" onclick="document.getElementById('modalCloseBtn').click()">完成</button>`
      );

      pending.forEach(item => {
        const sel = document.querySelector(`[data-adopt-target="${CSS.escape(item.id)}"]`);
        if (sel && item.suggested_node_id) sel.value = item.suggested_node_id;
      });

      function getCheckedSpecs() {
        const specs = [];
        document.querySelectorAll(".inbox-row-chk:checked").forEach(chk => {
          const iid = chk.getAttribute("data-chk-id");
          const sel = document.querySelector(`[data-adopt-target="${CSS.escape(iid)}"]`);
          specs.push({ inbox_item_id: iid, target_node_id: sel?.value || "" });
        });
        return specs;
      }

      function refreshBatchButtons() {
        const remainingRows = document.querySelectorAll("[data-inbox-row]").length;
        const checkedCount = document.querySelectorAll(".inbox-row-chk:checked").length;
        document.getElementById("modalTitle").textContent =
          `📡 最新实验进展扫描中心（更新已入树 ${updatedCount} 项 · 待归档 ${remainingRows} 项）`;
        for (const btnId of ["batchAdoptTopBtn", "batchAdoptFootBtn"]) {
          const b = document.getElementById(btnId);
          if (b) {
            b.disabled = checkedCount === 0;
            b.textContent = `✅ 一键采纳挂入目标树 (${checkedCount} 项)`;
          }
        }
        const ignBtn = document.getElementById("batchIgnoreSelectedBtn");
        if (ignBtn) ignBtn.disabled = checkedCount === 0;
        const allChk = document.getElementById("inboxSelectAllChk");
        if (allChk) allChk.checked = remainingRows > 0 && checkedCount === remainingRows;
      }

      document.getElementById("inboxSelectAllChk")?.addEventListener("change", ev => {
        const on = ev.target.checked;
        document.querySelectorAll(".inbox-row-chk").forEach(c => { c.checked = on; });
        refreshBatchButtons();
      });
      document.querySelectorAll(".inbox-row-chk").forEach(c => c.addEventListener("change", refreshBatchButtons));

      async function runBatchAdopt() {
        const specs = getCheckedSpecs();
        if (!specs.length) return toast("请至少勾选一项要采纳的进展");
        for (const btnId of ["batchAdoptTopBtn", "batchAdoptFootBtn"]) {
          const b = document.getElementById(btnId);
          if (b) { b.disabled = true; b.textContent = `正在批量挂入目标树 (${specs.length} 项)…`; }
        }
        try {
          const res = await api("/api/inbox/adopt-batch", {
            method: "POST",
            body: { project_id: state.project.project_id, items: specs }
          });
          await reloadCurrentProject(false);
          if (res.experiments?.length) {
            const lastExp = res.experiments[res.experiments.length - 1];
            state.selectedNodeId = lastExp.node_id;
            state.focusedExpId = lastExp.id;
          }
          closeModal();
          renderAll();
          toast(`✅ 已一键将 ${res.adopted_count} 项最新实验进展采纳挂入目标树！`, 4500);
        } catch (err) {
          toast("批量采纳失败: " + err.message, 5000);
          refreshBatchButtons();
        }
      }

      document.getElementById("batchAdoptTopBtn")?.addEventListener("click", runBatchAdopt);
      document.getElementById("batchAdoptFootBtn")?.addEventListener("click", runBatchAdopt);

      document.getElementById("batchIgnoreSelectedBtn")?.addEventListener("click", async () => {
        const ids = getCheckedSpecs().map(s => s.inbox_item_id);
        if (!ids.length) return;
        try {
          const res = await api("/api/inbox/ignore-batch", { method: "POST", body: { inbox_item_ids: ids } });
          ids.forEach(id => document.querySelector(`[data-inbox-row="${CSS.escape(id)}"]`)?.remove());
          await reloadCurrentProject(false);
          refreshBatchButtons();
          toast(`已批量忽略 ${res.ignored_count} 项路径`);
        } catch (err) {
          toast("批量忽略失败: " + err.message);
        }
      });

      document.querySelectorAll("[data-preview-inbox]").forEach(b => {
        b.addEventListener("click", () => openArtifactPreviewModal(b.getAttribute("data-preview-inbox")));
      });
      document.querySelectorAll("[data-adopt-id]").forEach(b => {
        b.addEventListener("click", async () => {
          const id = b.getAttribute("data-adopt-id");
          const sel = document.querySelector(`[data-adopt-target="${CSS.escape(id)}"]`);
          b.disabled = true;
          try {
            const res = await api("/api/inbox/adopt", {
              method: "POST",
              body: { project_id: state.project.project_id, inbox_item_id: id, target_node_id: sel?.value }
            });
            document.querySelector(`[data-inbox-row="${CSS.escape(id)}"]`)?.remove();
            await reloadCurrentProject(false);
            state.selectedNodeId = res.experiment.node_id;
            state.focusedExpId = res.experiment.id;
            renderAll();
            refreshBatchButtons();
            toast("已挂入目标树: " + res.experiment.code);
            if (document.querySelectorAll("[data-inbox-row]").length === 0) closeModal();
          } catch (err) {
            b.disabled = false;
            toast("采纳失败: " + err.message);
          }
        });
      });
      document.querySelectorAll("[data-ignore-id]").forEach(b => {
        b.addEventListener("click", async () => {
          const id = b.getAttribute("data-ignore-id");
          await api("/api/inbox/ignore", { method: "POST", body: { inbox_item_id: id } });
          document.querySelector(`[data-inbox-row="${CSS.escape(id)}"]`)?.remove();
          await reloadCurrentProject(false);
          refreshBatchButtons();
          toast("已忽略该目录");
        });
      });
    }

    function providerOptionsHtml() {
      const pmap = state.providersStatus.providers || {};
      const active = state.providersStatus.active_provider || "deepseek";
      return Object.entries(pmap).map(([k, info]) =>
        `<option value="${esc(k)}" ${k === active ? "selected" : ""}>${esc(info.label)} (${esc(info.model)}) ${info.ready ? "✓密钥就绪" : "⚠️缺密钥"}</option>`
      ).join("");
    }

    function openRewriteExpModal(expId) {
      const exp = state.project.experiments.find(e => e.id === expId);
      if (!exp) return;
      openModal(
        `✨ 一键大白话重写 · ${exp.code}`,
        `<p style="margin-top:0;color:var(--ink-secondary)">系统将自动注入 NLPU 项目黑话词典，将晦涩内部代号翻译为通透的大白话科研笔记，<strong>永不覆盖 Agent 原文</strong>，并在重写后自动校验关键数字是否遗漏。</p>
         <div class="form-field"><label>选择重写所用模型（仅本次点击调用 1 次 API）</label><select id="rwProvider">${providerOptionsHtml()}</select></div>
         <div class="form-field"><label>附加微调要求（可选）</label><input id="rwCustom" placeholder="例如：重点讲清楚为什么负例误报增加了、解释清楚 Q2 和 CTRL 的差别"></div>`,
        `<button class="btn btn-primary" id="rwRunBtn">立即生成大白话重写版</button>`
      );
      document.getElementById("rwRunBtn").onclick = async () => {
        const btn = document.getElementById("rwRunBtn");
        btn.disabled = true;
        btn.textContent = "正在调用大模型重写中（约 8~20 秒）…";
        try {
          await api("/api/rewrite/experiment", {
            method: "POST",
            body: {
              project_id: state.project.project_id,
              exp_id: expId,
              provider_key: document.getElementById("rwProvider").value,
              custom_instruction: document.getElementById("rwCustom").value
            }
          });
          state.textMode = "plain";
          syncTextModeButtons();
          await reloadCurrentProject(false);
          closeModal();
          toast("✨ 大白话重写完成（可随时切双栏对照核对原文）！");
        } catch (err) {
          toast("重写失败: " + err.message, 5500);
          btn.disabled = false;
          btn.textContent = "重试生成";
        }
      };
    }

    function openSynthesizeNodeModal(node) {
      openModal(
        `✨ 一键汇总分目标进展 · ${node.code} ${node.title}`,
        `<p style="margin-top:0;color:var(--ink-secondary)">将汇总该分目标（及其子分目标）下的全部实验卡与关联 RQ，自动生成通俗的阶段性进展、最佳结论与当前卡点小结。</p>
         <div class="form-field"><label>调用模型</label><select id="synProvider">${providerOptionsHtml()}</select></div>
         <div class="form-field"><label>额外侧重点（可选）</label><input id="synCustom" placeholder="例如：适合组会汇报口吻，突出下一步待决问题"></div>`,
        `<button class="btn btn-primary" id="synRunBtn">生成分目标通俗汇总</button>`
      );
      document.getElementById("synRunBtn").onclick = async () => {
        const btn = document.getElementById("synRunBtn");
        btn.disabled = true;
        btn.textContent = "正在汇总下属实验…";
        try {
          await api("/api/rewrite/node-summary", {
            method: "POST",
            body: {
              project_id: state.project.project_id,
              node_id: node.id,
              provider_key: document.getElementById("synProvider").value,
              custom_instruction: document.getElementById("synCustom").value
            }
          });
          await reloadCurrentProject(false);
          closeModal();
          toast("✨ 分目标进展汇总已更新！");
        } catch (err) {
          toast("汇总失败: " + err.message, 5500);
          btn.disabled = false;
          btn.textContent = "重试";
        }
      };
    }

    function openImportMarkdownModal(prefillText = "", prefillPath = "") {
      openModal(
        "✨ 导入 / 粘贴晦涩 Agent 报告 → 一键拆解五要素并通俗重写",
        `<div class="form-grid">
           <div class="form-field"><label>或从项目白名单本地路径加载（如 v54_fv_routing_review_and_plan.md）</label>
             <div style="display:flex;gap:6px"><input id="impPath" style="flex:1" value="${esc(prefillPath)}" placeholder="相对主仓或 /data2 绝对路径"><button class="btn btn-sm" id="impLoadBtn">读取文件</button></div>
           </div>
           <div class="form-field"><label>重写模型</label><select id="impProvider">${providerOptionsHtml()}</select></div>
           <div class="form-field full"><label>晦涩报告原文（Markdown / 日志摘要）</label><textarea id="impText" style="min-height:190px;font-family:var(--font-mono)">${esc(prefillText)}</textarea></div>
           <div class="form-field full"><label>附加指令（可选）</label><input id="impCustom" placeholder="例如：重点提取 C1~C5 各策略对照及两处评估代码缺陷"></div>
         </div>`,
        `<button class="btn btn-primary" id="impRunBtn">✨ 一键拆解五要素 + 大白话重写</button>`
      );
      document.getElementById("impLoadBtn").onclick = async () => {
        const p = document.getElementById("impPath").value.trim();
        if (!p) return;
        try {
          const res = await api(`/api/artifact?path=${encodeURIComponent(p)}`);
          if (res.kind !== "file") return toast("该路径是目录，请填入具体 .md/.txt/.json 文件路径");
          document.getElementById("impText").value = res.content;
          toast("已读取本地文档");
        } catch (err) {
          toast(err.message);
        }
      };
      document.getElementById("impRunBtn").onclick = async () => {
        const md = document.getElementById("impText").value.trim();
        if (!md) return toast("请先粘贴或读取报告文本");
        const btn = document.getElementById("impRunBtn");
        btn.disabled = true;
        btn.textContent = "大模型正在拆解结构并翻译黑话（约 12~25 秒）…";
        try {
          const res = await api("/api/rewrite/decompose", {
            method: "POST",
            body: {
              project_id: state.project.project_id,
              markdown_text: md,
              source_label: document.getElementById("impPath").value.trim(),
              provider_key: document.getElementById("impProvider").value,
              custom_instruction: document.getElementById("impCustom").value
            }
          });
          const d = res.draft;
          const draftExp = {
            id: "",
            node_id: d.suggested_node_id || state.selectedNodeId,
            code: d.code || "New-Exp",
            title: d.title || "导入实验记录",
            date: new Date().toISOString().slice(0, 10),
            status: "completed",
            evidence_level: d.evidence_level || "offline_replay",
            models: [],
            metrics: d.metrics || {},
            problem: { raw: d.raw_excerpt?.problem || "", plain: d.plain?.problem || "", rewrite_model: d.rewrite_model },
            experiment: { raw: d.raw_excerpt?.experiment || "", plain: d.plain?.experiment || "", rewrite_model: d.rewrite_model },
            data_analyzed: { raw: d.raw_excerpt?.data_analyzed || "", plain: d.plain?.data_analyzed || "", rewrite_model: d.rewrite_model },
            results: { raw: d.raw_excerpt?.results || "", plain: d.plain?.results || "", rewrite_model: d.rewrite_model },
            relations_prose: { raw: d.raw_excerpt?.relations_prose || "", plain: d.plain?.relations_prose || "", rewrite_model: d.rewrite_model },
            artifacts: document.getElementById("impPath").value.trim()
              ? [{ label: document.getElementById("impPath").value.trim().split("/").pop(), path: document.getElementById("impPath").value.trim(), kind: "doc" }]
              : []
          };
          openEditExpModal(draftExp, draftExp.node_id, true);
          toast("✨ 已拆解为结构化五要素草稿，核对后点击保存即可入树！");
        } catch (err) {
          toast("拆解失败: " + err.message, 5500);
          btn.disabled = false;
          btn.textContent = "重试拆解";
        }
      };
    }

    async function openArtifactPreviewModal(targetPath) {
      if (STANDALONE) {
        openModal("关联路径（离线快照模式）", `<p>文件路径：<code>${esc(targetPath)}</code></p><p style="color:var(--ink-secondary)">离线导出的单文件 HTML 不打包宿主机原始账本，启动本地 Web 服务后可一键在线预览。</p>`);
        return;
      }
      try {
        const res = await api(`/api/artifact?path=${encodeURIComponent(targetPath)}`);
        if (res.kind === "directory") {
          openModal(
            "📁 目录只读浏览 · " + res.path,
            `<div style="display:grid;gap:4px">
              ${res.entries.map(ent => `
                <div style="display:flex;justify-content:space-between;padding:6px 10px;border:1px solid var(--border);border-radius:6px;cursor:pointer" data-sub-art="${esc(ent.path)}">
                  <span style="font-family:var(--font-mono)">${ent.is_dir ? "📁" : "📄"} ${esc(ent.name)}</span>
                  <span style="font-size:12px;color:var(--ink-tertiary)">${ent.size_bytes != null ? (ent.size_bytes / 1024).toFixed(1) + " KB · " : ""}${esc(ent.modified_at || "")}</span>
                </div>
              `).join("")}
            </div>`
          );
          document.querySelectorAll("[data-sub-art]").forEach(el => {
            el.addEventListener("click", () => openArtifactPreviewModal(el.getAttribute("data-sub-art")));
          });
        } else {
          openModal(
            "📄 本地原始材料只读预览 · " + res.path.split("/").pop(),
            `<div style="font-family:var(--font-mono);font-size:11.5px;color:var(--ink-secondary);margin-bottom:8px">
               ${esc(res.path)} (${(res.size_bytes / 1024).toFixed(1)} KB)
               ${res.truncated ? " · ⚠️ 超出预览上限已截断前 192KB" : ""}
               ${res.redacted_gold ? " · 🔒 已自动脱敏隐藏 Gold 字段" : ""}
             </div>
             <pre class="code-preview">${esc(res.content)}</pre>`,
            `<button class="btn btn-tonal" id="decomposeFromPreviewBtn">✨ 以此文件内容拆解生成新实验卡</button>`
          );
          document.getElementById("decomposeFromPreviewBtn").onclick = () => openImportMarkdownModal(res.content, res.path);
        }
      } catch (err) {
        toast("无法预览: " + err.message, 4500);
      }
    }

    function openNodeModal(existingNode, defaultParentId) {
      const isEdit = Boolean(existingNode);
      const parentOpts = `<option value="">（作为顶层总目标根节点）</option>` +
        state.project.nodes
          .filter(n => !isEdit || n.id !== existingNode.id)
          .map(n => `<option value="${esc(n.id)}">${esc(n.code)} · ${esc(n.title)}</option>`).join("");

      openModal(
        isEdit ? `编辑目标节点 · ${existingNode.code}` : "新增子分目标节点",
        `<div class="form-grid">
          <div class="form-field"><label>节点编号（如 G5.4）</label><input id="nCode" value="${esc(existingNode?.code || "")}"></div>
          <div class="form-field"><label>进展状态</label>
            <select id="nStatus">
              ${Object.entries(GOAL_STATUS_LABELS).map(([k, v]) => `<option value="${k}" ${existingNode?.status === k ? "selected" : ""}>${v}</option>`).join("")}
            </select>
          </div>
          <div class="form-field full"><label>分目标标题</label><input id="nTitle" value="${esc(existingNode?.title || "")}"></div>
          <div class="form-field full"><label>父节点</label><select id="nParent">${parentOpts}</select></div>
          <div class="form-field full"><label>代表指标徽章（显示在树节点底部）</label><input id="nMetric" value="${esc(existingNode?.headline_metric || "")}" placeholder="如 Train-149 空初稿: 63.37%"></div>
          <div class="form-field full"><label>核心研究假设 / 定位</label><textarea id="nHyp">${esc(existingNode?.hypothesis || "")}</textarea></div>
          <div class="form-field full"><label>阶段进展小结（大白话版）</label><textarea id="nPlain">${esc(existingNode?.summary?.plain || "")}</textarea></div>
          <div class="form-field full"><label>阶段进展小结（Agent 严谨原文）</label><textarea id="nRaw">${esc(existingNode?.summary?.raw || "")}</textarea></div>
        </div>`,
        `${isEdit && existingNode.parent_id ? `<button class="btn" style="color:var(--g-red);margin-right:auto" id="nDelBtn">删除空节点</button>` : ""}
         <button class="btn btn-primary" id="nSaveBtn">保存节点</button>`
      );
      document.getElementById("nParent").value = isEdit ? (existingNode.parent_id || "") : (defaultParentId || "");
      document.getElementById("nSaveBtn").onclick = async () => {
        const payload = {
          id: existingNode?.id || "",
          parent_id: document.getElementById("nParent").value || null,
          code: document.getElementById("nCode").value.trim(),
          title: document.getElementById("nTitle").value.trim(),
          status: document.getElementById("nStatus").value,
          headline_metric: document.getElementById("nMetric").value.trim(),
          hypothesis: document.getElementById("nHyp").value.trim(),
          summary: {
             ...(existingNode?.summary || {}),
            plain: document.getElementById("nPlain").value.trim(),
            raw: document.getElementById("nRaw").value.trim()
          },
          rqs: existingNode?.rqs || [],
          tags: existingNode?.tags || []
        };
        if (!payload.title) return toast("标题不能为空");
        const res = await api(`/api/projects/${state.project.project_id}/nodes`, { method: "POST", body: payload });
        state.selectedNodeId = res.node.id;
        await reloadCurrentProject(false);
        closeModal();
        toast("已保存目标节点");
      };
      const delBtn = document.getElementById("nDelBtn");
      if (delBtn) {
        delBtn.onclick = async () => {
          try {
            await api(`/api/projects/${state.project.project_id}/nodes/${existingNode.id}`, { method: "DELETE" });
            state.selectedNodeId = existingNode.parent_id;
            await reloadCurrentProject(false);
            closeModal();
            toast("节点已删除");
          } catch (err) { toast(err.message); }
        };
      }
    }

    function openRqModal(node, existingRq) {
      openModal(
        existingRq ? `编辑研究问题 · ${existingRq.code}` : `在 ${node.code} 下新增研究问题 (RQ)`,
        `<div class="form-grid">
          <div class="form-field"><label>RQ 编号（如 RQ5）</label><input id="rqCode" value="${esc(existingRq?.code || "")}"></div>
          <div class="form-field"><label>回答状态</label>
            <select id="rqStatus">
              ${Object.entries(RQ_STATUS_LABELS).map(([k, v]) => `<option value="${k}" ${existingRq?.status === k ? "selected" : ""}>${v}</option>`).join("")}
            </select>
          </div>
          <div class="form-field full"><label>研究问题表述</label><input id="rqQ" value="${esc(existingRq?.question || "")}"></div>
          <div class="form-field full"><label>必须给出的对照与验证判据</label><textarea id="rqCrit">${esc(existingRq?.criteria || "")}</textarea></div>
          <div class="form-field full"><label>当前结论摘要</label><textarea id="rqConc">${esc(existingRq?.conclusion || "")}</textarea></div>
          <div class="form-field full"><label>对下一步实验决策的指导</label><input id="rqDec" value="${esc(existingRq?.decision_impact || "")}"></div>
        </div>`,
        `<button class="btn btn-primary" id="rqSaveBtn">保存 RQ</button>`
      );
      document.getElementById("rqSaveBtn").onclick = async () => {
        const rqPayload = {
          id: existingRq?.id || "",
          node_id: node.id,
          code: document.getElementById("rqCode").value.trim(),
          status: document.getElementById("rqStatus").value,
          question: document.getElementById("rqQ").value.trim(),
          criteria: document.getElementById("rqCrit").value.trim(),
          conclusion: document.getElementById("rqConc").value.trim(),
          decision_impact: document.getElementById("rqDec").value.trim()
        };
        if (!rqPayload.question) return toast("请填写研究问题");
        await api(`/api/projects/${state.project.project_id}/rqs`, { method: "POST", body: rqPayload });
        await reloadCurrentProject(false);
        closeModal();
        toast("已保存 RQ");
      };
    }

    function openEditExpModal(existingExp, defaultNodeId = "", isImportedDraft = false) {
      const isEdit = Boolean(existingExp && existingExp.id);
      const exp = existingExp || {};
      const m = exp.metrics || {};
      const nodeOpts = state.project.nodes.map(n =>
        `<option value="${esc(n.id)}" ${(exp.node_id || defaultNodeId) === n.id ? "selected" : ""}>${esc(n.code)} · ${esc(n.title)}</option>`
      ).join("");

      const relJson = JSON.stringify(exp.relations || [], null, 2);
      const artJson = JSON.stringify(exp.artifacts || [], null, 2);
      const rqJson = JSON.stringify(exp.rq_bindings || [], null, 2);

      openModal(
        isEdit ? `编辑实验记录 · ${exp.code}` : (isImportedDraft ? "确认导入拆解的新实验卡" : "新增实验记录"),
        `<div class="form-grid">
          <div class="form-field"><label>实验短代号</label><input id="eCode" value="${esc(exp.code || "")}" placeholder="如 v5.4-C3-Replay"></div>
          <div class="form-field"><label>日期</label><input id="eDate" value="${esc(exp.date || new Date().toISOString().slice(0, 10))}"></div>
          <div class="form-field full"><label>实验标题</label><input id="eTitle" value="${esc(exp.title || "")}"></div>
          <div class="form-field"><label>挂载分目标节点</label><select id="eNode">${nodeOpts}</select></div>
          <div class="form-field"><label>证据等级（防误比标签）</label>
            <select id="eEv">
              ${Object.entries(EVIDENCE_LABELS).map(([k, v]) => `<option value="${k}" ${exp.evidence_level === k ? "selected" : ""}>${v}</option>`).join("")}
            </select>
          </div>
          <div class="form-field"><label>状态</label>
            <select id="eStatus">
              ${Object.entries(EXP_STATUS_LABELS).map(([k, v]) => `<option value="${k}" ${exp.status === k ? "selected" : ""}>${v}</option>`).join("")}
            </select>
          </div>
          <div class="form-field"><label>数据集与分母说明</label><input id="mSplit" value="${esc(m.dataset_split || "")}" placeholder="如 Train-149 (pos=120, neg=28)"></div>
          <div class="form-field"><label>分母对齐键 (denominator_key)</label><input id="mKey" value="${esc(m.denominator_key || "")}" placeholder="如 train-149 / blind-93"></div>
          <div class="form-field"><label>正例 Macro F1 (%)</label><input id="mF1" type="number" step="0.01" value="${m.positive_macro_f1 ?? ""}"></div>
          <div class="form-field"><label>正式负例留空率</label><input id="mNeg" value="${esc(m.negative_clean_empty || "")}" placeholder="如 21/28 (75.0%)"></div>
          <div class="form-field"><label>负例误报方法数 (FP)</label><input id="mFp" type="number" value="${m.negative_fp_methods ?? ""}"></div>
          <div class="form-field"><label>成本 / 唤醒数</label><input id="mCost" value="${esc(m.cost_or_wakeups || "")}"></div>
          <div class="form-field"><label>统计显著性 / p 值</label><input id="mSig" value="${esc(m.stat_significance || "")}"></div>

          ${FIVE_ELEMENTS.map(([k, label]) => `
            <div class="form-field"><label>${esc(label)}（大白话通俗版）</label><textarea id="plain_${k}">${esc(exp[k]?.plain || "")}</textarea></div>
            <div class="form-field"><label>${esc(label)}（Agent 原文 / 严谨记录）</label><textarea id="raw_${k}">${esc(exp[k]?.raw || "")}</textarea></div>
          `).join("")}

          <div class="form-field full">
            <label>关联实验有向边 JSON（target_exp_id, relation_type: evolves_from/compares_baseline/reuses_data/fixes_or_refutes/ablates, note）</label>
            <textarea id="eRels" style="font-family:var(--font-mono);min-height:64px">${esc(relJson)}</textarea>
          </div>
          <div class="form-field">
            <label>关联 RQ 证据 JSON（rq_id, stance, evidence）</label>
            <textarea id="eRqs" style="font-family:var(--font-mono);min-height:64px">${esc(rqJson)}</textarea>
          </div>
          <div class="form-field">
            <label>关联本地文件路径 JSON（label, path, kind）</label>
            <textarea id="eArts" style="font-family:var(--font-mono);min-height:64px">${esc(artJson)}</textarea>
          </div>
        </div>`,
        `${isEdit ? `<button class="btn" style="color:var(--g-red);margin-right:auto" id="eDelBtn">删除实验卡</button>` : ""}
         <button class="btn btn-primary" id="eSaveBtn">保存实验记录</button>`
      );

      document.getElementById("eSaveBtn").onclick = async () => {
        let relations = [], artifacts = [], rq_bindings = [];
        try {
          relations = JSON.parse(document.getElementById("eRels").value || "[]");
          rq_bindings = JSON.parse(document.getElementById("eRqs").value || "[]");
          artifacts = JSON.parse(document.getElementById("eArts").value || "[]");
        } catch (err) {
          return toast("关联 JSON 格式有误: " + err.message);
        }
        const payload = {
          ...(exp || {}),
          id: isEdit ? exp.id : "",
          node_id: document.getElementById("eNode").value,
          code: document.getElementById("eCode").value.trim(),
          title: document.getElementById("eTitle").value.trim(),
          date: document.getElementById("eDate").value.trim(),
          status: document.getElementById("eStatus").value,
          evidence_level: document.getElementById("eEv").value,
          metrics: {
            ...(exp.metrics || {}),
            dataset_split: document.getElementById("mSplit").value.trim(),
            denominator_key: document.getElementById("mKey").value.trim() || "unspecified",
            positive_macro_f1: document.getElementById("mF1").value === "" ? null : Number(document.getElementById("mF1").value),
            negative_clean_empty: document.getElementById("mNeg").value.trim() || "—",
            negative_fp_methods: document.getElementById("mFp").value === "" ? null : Number(document.getElementById("mFp").value),
            cost_or_wakeups: document.getElementById("mCost").value.trim() || "—",
            stat_significance: document.getElementById("mSig").value.trim() || "—"
          },
          relations,
          rq_bindings,
          artifacts
        };
        for (const [k] of FIVE_ELEMENTS) {
          payload[k] = {
            ...(exp[k] || {}),
            plain: document.getElementById("plain_" + k).value.trim(),
            raw: document.getElementById("raw_" + k).value.trim()
          };
        }
        if (!payload.title) return toast("实验标题不能为空");
        try {
          const res = await api(`/api/projects/${state.project.project_id}/experiments`, { method: "POST", body: payload });
          state.selectedNodeId = res.experiment.node_id;
          state.focusedExpId = res.experiment.id;
          await reloadCurrentProject(false);
          closeModal();
          toast("已保存实验卡: " + res.experiment.code);
        } catch (err) {
          toast("保存失败: " + err.message, 5000);
        }
      };

      document.getElementById("eDelBtn")?.addEventListener("click", async () => {
        await api(`/api/projects/${state.project.project_id}/experiments/${exp.id}`, { method: "DELETE" });
        state.focusedExpId = null;
        await reloadCurrentProject(false);
        closeModal();
        toast("已删除实验卡");
      });
    }

    async function openSettingsModal() {
      const st = await api("/api/providers");
      state.providersStatus = st;
      const rows = Object.entries(st.providers || {}).map(([key, cfg]) => `
        <div class="surface-card" style="padding:12px 14px;margin-bottom:10px">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <strong>${esc(cfg.label)} (<code>${esc(key)}</code>)</strong>
            <span class="chip ${cfg.ready ? "chip-validated" : "chip-finding_warning"}">${cfg.ready ? "✓ " + esc(cfg.credential_source) : "⚠️ 未检测到密钥"}</span>
          </div>
          <div class="form-grid" style="margin-top:8px">
            <div class="form-field"><label>Base URL</label><input data-p-url="${esc(key)}" value="${esc(cfg.base_url)}"></div>
            <div class="form-field"><label>Model 名称</label><input data-p-model="${esc(key)}" value="${esc(cfg.model)}"></div>
            <div class="form-field"><label>本地密钥文件路径</label><input data-p-file="${esc(key)}" value="${esc(cfg.api_key_file)}"></div>
            <div class="form-field"><label>或环境变量名（不落盘保存明文密钥）</label><input data-p-env="${esc(key)}" value="${esc(cfg.api_key_env)}"></div>
          </div>
        </div>
      `).join("");

      openModal(
        "⚙️ 一键重写大模型接口配置（绝不自动后台发起调用）",
        `<div class="form-field"><label>默认首选提供商</label><select id="setDefProv">${providerOptionsHtml()}</select></div>
         ${rows}`,
        `<button class="btn btn-primary" id="saveSettingsBtn">保存模型设置</button>`
      );
      document.getElementById("saveSettingsBtn").onclick = async () => {
        const providers = {};
        for (const [key, cfg] of Object.entries(st.providers || {})) {
          providers[key] = {
            label: cfg.label,
            base_url: document.querySelector(`[data-p-url="${key}"]`).value.trim(),
            model: document.querySelector(`[data-p-model="${key}"]`).value.trim(),
            api_key_file: document.querySelector(`[data-p-file="${key}"]`).value.trim(),
            api_key_env: document.querySelector(`[data-p-env="${key}"]`).value.trim()
          };
        }
        state.providersStatus = await api("/api/providers", {
          method: "PUT",
          body: { active_provider: document.getElementById("setDefProv").value, providers }
        });
        closeModal();
        toast("模型配置已更新");
      };
    }

    function openNewProjectModal() {
      openModal(
        "新建独立课题目标树",
        `<div class="form-field"><label>课题英文标识 ID（如 formal-agent-v2）</label><input id="npId" placeholder="小写字母、数字与短横线"></div>
         <div class="form-field"><label>课题名称</label><input id="npTitle" placeholder="如 代码修复可验证基准研究"></div>
         <div class="form-field"><label>总目标核心假设</label><textarea id="npHyp"></textarea></div>`,
        `<button class="btn btn-primary" id="npCreateBtn">创建课题树</button>`
      );
      document.getElementById("npCreateBtn").onclick = async () => {
        const project_id = document.getElementById("npId").value.trim();
        const title = document.getElementById("npTitle").value.trim();
        const hypothesis = document.getElementById("npHyp").value.trim();
        if (!project_id || !title) return toast("请填写 ID 和课题名称");
        try {
          await api("/api/projects", { method: "POST", body: { project_id, title, hypothesis } });
          closeModal();
          await initApp(project_id);
          toast("已创建新课题树");
        } catch (err) { toast(err.message); }
      };
    }

    /* ==================== App Coordinator ==================== */
    function switchTab(tabName) {
      state.activeTab = tabName;
      document.querySelectorAll(".nav-tab").forEach(b => b.classList.toggle("active", b.dataset.tab === tabName));
      document.getElementById("treeView").classList.toggle("hidden", tabName !== "tree");
      document.getElementById("rqsView").classList.toggle("active", tabName === "rqs");
      document.getElementById("compareView").classList.toggle("active", tabName === "compare");
      document.getElementById("glossaryView").classList.toggle("active", tabName === "glossary");
      renderAll();
    }

    function syncTextModeButtons() {
      document.querySelectorAll("#textModeSeg button").forEach(b => {
        b.classList.toggle("active", b.dataset.mode === state.textMode);
      });
    }

    function renderAll() {
      if (!state.project) return;
      document.getElementById("compareCountBadge").textContent = String(state.compareExpIds.length);
      const hintEl = document.getElementById("filterSummaryHint");
      if (hintEl) {
        hintEl.textContent = `${state.project.nodes.length} 个目标节点 · ${allRQs().length} 项 RQ · ${state.project.experiments.length} 项实验`;
      }
      const pendingCnt = (state.inbox.items || []).filter(i => i.status === "pending").length;
      const ib = document.getElementById("inboxBadge");
      if (ib) {
        ib.textContent = String(pendingCnt);
        ib.style.display = pendingCnt > 0 ? "inline-flex" : "none";
      }
      populateFilterOptions();

      if (state.activeTab === "tree") {
        renderTreePane();
        renderDetailPane();
      } else if (state.activeTab === "rqs") {
        renderRqsView();
      } else if (state.activeTab === "compare") {
        renderCompareView();
      } else if (state.activeTab === "glossary") {
        renderGlossaryView();
      }
    }

    async function reloadCurrentProject(resetSelection = true) {
      if (STANDALONE) return;
      const pid = document.getElementById("projectSelect").value;
      const data = await api(`/api/bootstrap?project_id=${encodeURIComponent(pid)}`);
      state.projects = data.projects;
      state.project = data.project;
      state.glossary = data.glossary;
      state.inbox = data.inbox;
      state.providersStatus = data.providers_status;
      if (resetSelection || !state.project.nodes.some(n => n.id === state.selectedNodeId)) {
        const root = state.project.nodes.find(n => !n.parent_id) || state.project.nodes[0];
        state.selectedNodeId = root ? root.id : null;
        state.focusedExpId = null;
        state.compareExpIds = [];
      }
      renderAll();
    }

    async function initApp(preferredProjectId = "") {
      if (STANDALONE) {
        document.querySelectorAll(".write-only").forEach(el => el.style.display = "none");
        const payload = window.__STANDALONE_DATA__;
        state.projects = payload.projects || [payload.project];
        state.project = payload.project;
        state.glossary = payload.glossary || [];
        const sel = document.getElementById("projectSelect");
        sel.innerHTML = state.projects.map(p => `<option value="${esc(p.project_id)}">${esc(p.title)}</option>`).join("");
        sel.value = state.project.project_id;
        sel.onchange = () => {
          const next = (payload.all_projects || {})[sel.value];
          if (next) { state.project = next; state.selectedNodeId = next.nodes[0]?.id; renderAll(); }
        };
        state.selectedNodeId = state.project.nodes.find(n => !n.parent_id)?.id || state.project.nodes[0]?.id;
        renderAll();
        return;
      }

      const data = await api(`/api/bootstrap${preferredProjectId ? "?project_id=" + encodeURIComponent(preferredProjectId) : ""}`);
      state.projects = data.projects;
      state.project = data.project;
      state.glossary = data.glossary;
      state.inbox = data.inbox;
      state.providersStatus = data.providers_status;

      const sel = document.getElementById("projectSelect");
      sel.innerHTML = state.projects.map(p => `<option value="${esc(p.project_id)}">${esc(p.title)} (${p.experiment_count} 实验)</option>`).join("");
      sel.value = state.project.project_id;
      state.selectedNodeId = state.project.nodes.find(n => !n.parent_id)?.id || state.project.nodes[0]?.id;
      renderAll();
    }

    // Global Event Wiring
    document.getElementById("projectSelect").addEventListener("change", () => reloadCurrentProject(true));
    document.getElementById("newProjectBtn")?.addEventListener("click", openNewProjectModal);
    document.querySelectorAll(".nav-tab").forEach(btn => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));

    document.querySelectorAll("#textModeSeg button").forEach(btn => {
      btn.addEventListener("click", () => {
        state.textMode = btn.dataset.mode;
        syncTextModeButtons();
        renderAll();
      });
    });

    document.querySelectorAll("#leftModeSeg button").forEach(btn => {
      btn.addEventListener("click", () => {
        state.leftMode = btn.dataset.left;
        document.querySelectorAll("#leftModeSeg button").forEach(b => b.classList.toggle("active", b === btn));
        renderTreePane();
      });
    });

    document.getElementById("showExpNodesChk").addEventListener("change", ev => {
      state.showExpNodes = ev.target.checked;
      renderTreePane();
    });

    function updateZoom(next) {
      state.zoom = Math.min(1.8, Math.max(0.45, Math.round(next * 100) / 100));
      document.getElementById("zoomLabel").textContent = Math.round(state.zoom * 100) + "%";
      renderTreePane();
    }
    document.getElementById("zoomInBtn").onclick = () => updateZoom(state.zoom + 0.15);
    document.getElementById("zoomOutBtn").onclick = () => updateZoom(state.zoom - 0.15);
    document.getElementById("zoomFitBtn").onclick = () => updateZoom(1.0);

    // Drag-to-pan on SVG viewport
    (() => {
      const vp = document.getElementById("svgViewport");
      let dragging = false, sx = 0, sy = 0, sl = 0, st = 0;
      vp.addEventListener("mousedown", e => {
        if (e.target.closest(".svg-node-group")) return;
        dragging = true; sx = e.clientX; sy = e.clientY; sl = vp.scrollLeft; st = vp.scrollTop;
      });
      window.addEventListener("mousemove", e => {
        if (!dragging) return;
        vp.scrollLeft = sl - (e.clientX - sx);
        vp.scrollTop = st - (e.clientY - sy);
      });
      window.addEventListener("mouseup", () => { dragging = false; });
    })();

    document.getElementById("searchInput").addEventListener("input", ev => { state.filters.q = ev.target.value.trim(); renderAll(); });
    document.getElementById("statusFilter").addEventListener("change", ev => { state.filters.status = ev.target.value; renderAll(); });
    document.getElementById("splitFilter").addEventListener("change", ev => { state.filters.split = ev.target.value; renderAll(); });
    document.getElementById("rqFilter").addEventListener("change", ev => { state.filters.rq = ev.target.value; renderAll(); });
    document.getElementById("resetFilterBtn").onclick = () => {
      state.filters = { q: "", status: "", split: "", rq: "" };
      document.getElementById("searchInput").value = "";
      document.getElementById("statusFilter").value = "";
      document.getElementById("splitFilter").value = "";
      document.getElementById("rqFilter").value = "";
      renderAll();
    };

    document.getElementById("scanBtn")?.addEventListener("click", triggerLiveScanAndOpenInbox);
    document.getElementById("importMdBtn")?.addEventListener("click", () => openImportMarkdownModal());
    document.getElementById("settingsBtn")?.addEventListener("click", openSettingsModal);
    document.getElementById("exportHtmlBtn").addEventListener("click", () => {
      if (STANDALONE) {
        const blob = new Blob([document.documentElement.outerHTML], { type: "text/html;charset=utf-8" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = `${state.project.project_id}-snapshot.html`;
        a.click();
        return;
      }
      window.location.href = `/api/export-html?project_id=${encodeURIComponent(state.project.project_id)}`;
    });

    // Dark / Light Theme persistence
    const savedTheme = localStorage.getItem("nlpu_exp_theme") || "light";
    document.documentElement.setAttribute("data-theme", savedTheme);
    document.getElementById("themeBtn").textContent = savedTheme === "dark" ? "浅色" : "暗色";
    document.getElementById("themeBtn").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", cur);
      localStorage.setItem("nlpu_exp_theme", cur);
      document.getElementById("themeBtn").textContent = cur === "dark" ? "浅色" : "暗色";
    });

    document.getElementById("modalCloseBtn").addEventListener("click", closeModal);
    document.getElementById("modalBackdrop").addEventListener("click", e => {
      if (e.target.id === "modalBackdrop") closeModal();
    });

    initApp().catch(err => toast("加载失败: " + err.message, 6000));
  </script>
</body>
</html>
"""


def render_web_ui() -> str:
    return WEB_UI_TEMPLATE


def build_standalone_html(
    *,
    primary_project: dict[str, Any],
    all_projects: dict[str, dict[str, Any]],
    project_summaries: list[dict[str, Any]],
    glossary: list[dict[str, str]],
) -> str:
    """Embed project tree JSON into a zero-dependency offline single-file HTML."""
    payload = {
        "project": primary_project,
        "all_projects": all_projects,
        "projects": project_summaries,
        "glossary": glossary,
    }
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</script>", "<\\/script>")
    injection = f"<script>window.__STANDALONE_DATA__ = {safe_json};</script>"
    return WEB_UI_TEMPLATE.replace("<!--__STANDALONE_PAYLOAD__-->", injection)

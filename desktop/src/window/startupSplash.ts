const STARTUP_SPLASH_HTML = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Neo TTS</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f6f7fb;
      --card: #ffffff;
      --border: rgba(15, 23, 42, 0.08);
      --fg: #0f172a;
      --muted: #64748b;
      --accent: #2563eb;
      --track: rgba(37, 99, 235, 0.14);
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0f1117;
        --card: #161922;
        --border: rgba(255, 255, 255, 0.08);
        --fg: #f1f5f9;
        --muted: #94a3b8;
        --accent: #3b82f6;
        --track: rgba(59, 130, 246, 0.18);
      }
    }
    * { box-sizing: border-box; user-select: none; -webkit-user-select: none; }
    html, body {
      margin: 0;
      width: 100%;
      height: 100%;
      background: var(--bg);
      color: var(--fg);
      font-family: "Segoe UI", "Microsoft YaHei UI", system-ui, -apple-system, sans-serif;
      display: flex;
      align-items: center;
      justify-content: center;
      overflow: hidden;
    }
    .panel {
      width: 340px;
      padding: 32px 28px;
      border-radius: 16px;
      background: var(--card);
      border: 1px solid var(--border);
      box-shadow: 0 18px 40px rgba(0, 0, 0, 0.08);
      display: flex;
      flex-direction: column;
      align-items: center;
      text-align: center;
      gap: 14px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-size: 20px;
      font-weight: 700;
      letter-spacing: -0.01em;
    }
    .brand svg {
      width: 30px;
      height: 30px;
      color: var(--accent);
    }
    .status {
      font-size: 13px;
      font-weight: 500;
      color: var(--fg);
    }
    .hint {
      font-size: 12px;
      color: var(--muted);
      line-height: 1.5;
    }
    .bar {
      width: 100%;
      height: 4px;
      border-radius: 999px;
      background: var(--track);
      overflow: hidden;
      position: relative;
      margin-top: 4px;
    }
    .bar::after {
      content: "";
      position: absolute;
      inset: 0;
      width: 42%;
      border-radius: 999px;
      background: var(--accent);
      animation: slide 1.25s cubic-bezier(0.4, 0, 0.2, 1) infinite;
    }
    @keyframes slide {
      0% { transform: translateX(-110%); }
      100% { transform: translateX(260%); }
    }
  </style>
</head>
<body>
  <div class="panel">
    <div class="brand">
      <svg viewBox="0 0 32 32" aria-hidden="true">
        <path fill="currentColor" d="M13 26h-2c-3.9 0-7-3.1-7-7v-2h2v2c0 2.8 2.2 5 5 5h2zm5-8h10c1.1 0 2 .9 2 2v6c0 1.1-.9 2-2 2h-2.4l-1.7 3l-1.7-1l2.3-4H28v-6H18v6h3v2h-3c-1.1 0-2-.9-2-2v-6c0-1.1.9-2 2-2m10-4h-2v-2c0-2.8-2.2-5-5-5h-4V5h4c3.9 0 7 3.1 7 7zM2 11h6v2H2zm0-4h12v2H2zm0-4h12v2H2z"/>
      </svg>
      <span>Neo TTS</span>
    </div>
    <div class="status">正在启动语音合成服务…</div>
    <div class="bar" role="progressbar" aria-label="启动中"></div>
    <div class="hint">首次冷启动加载运行环境可能需要数秒，请稍候</div>
  </div>
</body>
</html>`;

export function buildStartupSplashUrl(): string {
	return `data:text/html;charset=utf-8,${encodeURIComponent(STARTUP_SPLASH_HTML)}`;
}

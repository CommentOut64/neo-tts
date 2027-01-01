import path from "node:path";
import process from "node:process";

import { BrowserWindow, shell } from "electron";

import type { RuntimeLogger } from "../logging/runtimeLogger";

const startupShowFallbackMs = 3_000;

export interface CreateMainWindowOptions {
	runtimeLogger?: RuntimeLogger;
}

function isHttpUrl(targetUrl: string): boolean {
	try {
		const url = new URL(targetUrl);
		return url.protocol === "http:" || url.protocol === "https:";
	} catch {
		return false;
	}
}

function resolveWindowIconPath(): string {
	const packagedResourcesPath = (process as NodeJS.Process & { resourcesPath?: string }).resourcesPath;
	if (typeof packagedResourcesPath === "string" && packagedResourcesPath.length > 0) {
		return path.join(packagedResourcesPath, "app-runtime", "frontend-dist", "512.ico");
	}

	return path.resolve(__dirname, "..", "..", "..", "frontend", "public", "512.ico");
}

export function createMainWindow(options: CreateMainWindowOptions = {}): BrowserWindow {
	const logger = options.runtimeLogger;
	const mainWindow = new BrowserWindow({
		width: 1360,
		height: 860,
		show: false,
		autoHideMenuBar: true,
		icon: resolveWindowIconPath(),
		webPreferences: {
			preload: path.join(__dirname, "..", "preload.js"),
			contextIsolation: true,
			// 必须关闭 sandbox：preload 需要 require("./ipc/channels") 读取通道常量，
			// 而沙箱化 preload 的 require 只能加载 electron/少量内置模块，相对模块会直接抛
			// "module not found: ./ipc/channels"，导致 window.neoTTS 整体缺失（getPathForFile、
			// 项目打开/保存对话框、更新入口全部失效）。contextIsolation 与 nodeIntegration 保持
			// 关闭，渲染进程仍拿不到 Node 能力。
			sandbox: false,
			nodeIntegration: false,
		},
	});

	let shown = false;
	let showFallbackTimer: ReturnType<typeof globalThis.setTimeout> | null = null;
	const showOnce = () => {
		if (shown) {
			return;
		}
		shown = true;
		if (showFallbackTimer !== null) {
			globalThis.clearTimeout(showFallbackTimer);
			showFallbackTimer = null;
		}
		mainWindow.show();
	};
	showFallbackTimer = globalThis.setTimeout(showOnce, startupShowFallbackMs);

	mainWindow.webContents.setWindowOpenHandler(({ url }) => {
		if (isHttpUrl(url)) {
			void shell.openExternal(url);
		}
		return { action: "deny" };
	});
	mainWindow.webContents.on("will-navigate", (event, targetUrl) => {
		const currentUrl = mainWindow.webContents.getURL();
		if (currentUrl.length === 0 || !isHttpUrl(currentUrl) || !isHttpUrl(targetUrl)) {
			return;
		}
		try {
			if (new URL(targetUrl).origin === new URL(currentUrl).origin) {
				return;
			}
		} catch {
			return;
		}
		event.preventDefault();
		void shell.openExternal(targetUrl);
	});

	mainWindow.once("ready-to-show", showOnce);
	// 页面加载失败时 `ready-to-show` 可能不会触发，此时也要显示窗口避免“进程在但窗口不见”。
	mainWindow.webContents.once("did-fail-load", showOnce);

	if (logger) {
		mainWindow.webContents.on("did-fail-load", (_event, errorCode, errorDescription, validatedURL, isMainFrame) => {
			logger.error(
				`[renderer:did-fail-load] code=${errorCode} mainFrame=${String(isMainFrame)} url=${validatedURL} desc=${errorDescription}`,
			);
		});
		mainWindow.webContents.on("render-process-gone", (_event, details) => {
			logger.error(`[renderer:gone] reason=${details.reason} exitCode=${details.exitCode}`);
		});
		mainWindow.webContents.on("console-message", (event) => {
			if (event.level !== "warning" && event.level !== "error") {
				return;
			}
			const source = event.sourceId ? ` (${event.sourceId}:${event.lineNumber})` : "";
			const line = `[renderer:console] ${event.message}${source}`;
			if (event.level === "error") {
				logger.error(line);
			} else {
				logger.warn(line);
			}
		});
	}

	return mainWindow;
}

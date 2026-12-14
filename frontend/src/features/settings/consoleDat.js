export const CONSOLE_DAT_FILENAME = "slippi_console.dat";
export const CONSOLE_DAT_FTP_SERVER_KEY = "slippi.consoleDat.ftpServer";
export const NICKNAME_MAX_LEN = 31;
export const FTP_SERVER_MAX_LEN = 63;
export const FTP_DIRECTORY_MAX_LEN = 63;
export const DEFAULT_FTP_PORT = 2121;
export const DEFAULT_FTP_DIRECTORY = "/var/data/slippi";

export function base64ToBytes(base64Value) {
  const binary = atob(base64Value);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

export function downloadConsoleDat(base64Value, filename = CONSOLE_DAT_FILENAME) {
  const blob = new Blob([base64ToBytes(base64Value)], { type: "application/octet-stream" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}

export function defaultNickname(sourceName) {
  return (sourceName || "").slice(0, NICKNAME_MAX_LEN);
}

export function readRememberedFtpServer() {
  try {
    return localStorage.getItem(CONSOLE_DAT_FTP_SERVER_KEY) || "";
  } catch {
    return "";
  }
}

export function rememberFtpServer(server) {
  try {
    if (server) {
      localStorage.setItem(CONSOLE_DAT_FTP_SERVER_KEY, server);
    }
  } catch {
    return;
  }
}
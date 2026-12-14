import { useRef, useState } from "react";

import { Button, buttonClass } from "../../../components/ui/Button";
import { Input } from "../../../components/ui/Input";
import { CheckIcon, CopyIcon, DownloadIcon, XMarkIcon } from "../../../components/ui/icons";
import { useDismiss } from "../../../components/ui/useDismiss";
import { cn } from "../../../lib/cn";
import { buildMyConsoleDat } from "../../../lib/api/admin";
import {
  DEFAULT_FTP_DIRECTORY,
  DEFAULT_FTP_PORT,
  FTP_DIRECTORY_MAX_LEN,
  FTP_SERVER_MAX_LEN,
  NICKNAME_MAX_LEN,
  defaultNickname,
  downloadConsoleDat,
  readRememberedFtpServer,
  rememberFtpServer,
} from "../consoleDat";

const DAEMON_REPO_URL = "https://github.com/agiera/Slippi-Replay-Client-Daemon";

const TABS = [
  { id: "wii", label: "Wii" },
  { id: "daemon", label: "Slippi Replay Client Daemon" },
];

const LABEL_CLASS = "mb-1 block text-sm font-medium text-gray-300";

export function TokenSetupModal({ token, username, sourceName, onClose }) {
  const [tab, setTab] = useState("wii");
  const [nickname, setNickname] = useState(() => defaultNickname(sourceName));
  const [ftpEnabled, setFtpEnabled] = useState(true);
  const [ftpServer, setFtpServer] = useState(() => readRememberedFtpServer());
  const [ftpPort, setFtpPort] = useState(String(DEFAULT_FTP_PORT));
  const [ftpDirectory, setFtpDirectory] = useState(DEFAULT_FTP_DIRECTORY);
  const [tokenCopied, setTokenCopied] = useState(false);
  const [building, setBuilding] = useState(false);
  const [error, setError] = useState("");
  const panelRef = useRef(null);

  useDismiss(panelRef, true, onClose);

  const portNumber = Number(ftpPort);
  const portValid = Number.isInteger(portNumber) && portNumber >= 1 && portNumber <= 65535;

  async function onCopyToken() {
    try {
      await navigator.clipboard.writeText(token);
      setTokenCopied(true);
      setTimeout(() => setTokenCopied(false), 2000);
    } catch {
      setTokenCopied(false);
    }
  }

  async function onDownload() {
    if (!portValid) {
      setError("FTP port must be a whole number between 1 and 65535.");
      return;
    }
    setError("");
    setBuilding(true);
    try {
      const response = await buildMyConsoleDat({
        token,
        nickname: nickname.trim() || undefined,
        ftp_enabled: ftpEnabled,
        ftp_server: ftpServer.trim() || undefined,
        ftp_port: portNumber,
        ftp_directory: ftpDirectory.trim() || undefined,
      });
      rememberFtpServer(ftpServer.trim());
      downloadConsoleDat(response.console_dat_base64);
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "Could not build slippi_console.dat.");
    } finally {
      setBuilding(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-gray-950/75 p-4">
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-label="Source setup"
        className="max-h-[85vh] w-full max-w-xl overflow-y-auto rounded-lg bg-gray-900 p-6 shadow-xl ring-1 ring-white/10"
      >
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 className="text-base font-semibold text-white">Set up this source</h3>
            <p className="mt-1 text-sm text-gray-400">Copy the token now. It will not be shown again.</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className={buttonClass({ variant: "ghost", size: "sm", className: "p-2" })}
            aria-label="Close"
          >
            <XMarkIcon className="h-5 w-5" />
          </button>
        </div>

        <div className="mt-4 flex gap-1 rounded-md bg-white/5 p-1" role="tablist">
          {TABS.map((item) => (
            <button
              key={item.id}
              type="button"
              role="tab"
              aria-selected={tab === item.id}
              onClick={() => setTab(item.id)}
              className={cn(
                "flex-1 cursor-pointer rounded px-3 py-1.5 text-sm font-semibold",
                tab === item.id ? "bg-indigo-500/20 text-white" : "text-gray-400 hover:text-white",
              )}
            >
              {item.label}
            </button>
          ))}
        </div>

        {tab === "wii" ? (
          <div className="mt-4">
            <p className="text-sm leading-relaxed text-gray-300">
              Download <span className="font-mono text-gray-100">slippi_console.dat</span>, then copy it to the root
              of the SD card for the Wii that will upload replays.
            </p>
            <div className="mt-3 space-y-3">
              <label className="block">
                <span className={LABEL_CLASS}>Nickname</span>
                <Input
                  value={nickname}
                  onChange={(event) => setNickname(event.target.value)}
                  maxLength={NICKNAME_MAX_LEN}
                  placeholder="Console nickname"
                />
              </label>
              <label className="flex items-center gap-2 text-sm text-gray-300">
                <input
                  type="checkbox"
                  checked={ftpEnabled}
                  onChange={(event) => setFtpEnabled(event.target.checked)}
                  className="h-4 w-4 rounded border-white/20 bg-white/5 accent-indigo-500"
                />
                FTP enabled
              </label>
              <label className="block">
                <span className={LABEL_CLASS}>FTP server</span>
                <Input
                  value={ftpServer}
                  onChange={(event) => setFtpServer(event.target.value)}
                  maxLength={FTP_SERVER_MAX_LEN}
                  placeholder="Hostname or IP"
                  autoComplete="off"
                />
              </label>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="block">
                  <span className={LABEL_CLASS}>FTP port</span>
                  <Input
                    type="number"
                    min={1}
                    max={65535}
                    value={ftpPort}
                    onChange={(event) => setFtpPort(event.target.value)}
                  />
                </label>
                <label className="block">
                  <span className={LABEL_CLASS}>Directory</span>
                  <Input
                    value={ftpDirectory}
                    onChange={(event) => setFtpDirectory(event.target.value)}
                    maxLength={FTP_DIRECTORY_MAX_LEN}
                    placeholder={DEFAULT_FTP_DIRECTORY}
                  />
                </label>
              </div>
              <p className="text-xs leading-relaxed text-gray-500">
                The FTP username is always set to {username} and the password to the token below; those two come from
                your account and cannot be changed here.
              </p>
            </div>
            <Button type="button" onClick={onDownload} disabled={building} className="mt-4 w-full">
              <DownloadIcon className="h-4 w-4" />
              {building ? "Building..." : "Download slippi_console.dat"}
            </Button>
            {error ? <p className="mt-2 text-sm text-red-400">{error}</p> : null}
          </div>
        ) : (
          <div className="mt-4 space-y-3 text-sm leading-relaxed text-gray-300">
            <p>
              Uploading from a PC instead? The{" "}
              <a
                href={DAEMON_REPO_URL}
                target="_blank"
                rel="noreferrer"
                className="font-semibold text-indigo-300 underline hover:text-white"
              >
                Slippi Replay Client Daemon
              </a>{" "}
              is a tray app for Linux, macOS and Windows that watches a folder and uploads new replays to this server.
            </p>
            <ol className="list-decimal space-y-1.5 pl-5">
              <li>Install and start the daemon from the repository above.</li>
              <li>
                From its tray menu, set the server URL to this site, the upload path to{" "}
                <span className="font-mono text-gray-100">/api/v1/uploads/files</span>, and a watch folder.
              </li>
              <li>
                Set its API token to the token below. The daemon stores it in your OS keychain when available and
                skips files the server already has.
              </li>
            </ol>
            <p className="text-xs text-gray-500">
              Advanced: the daemon also reads SLIPPI_REPLAY_SERVER_URL, SLIPPI_REPLAY_UPLOAD_PATH,
              SLIPPI_REPLAY_SERVER_API_TOKEN and SLIPPI_REPLAY_WATCH_DIR from a .env file, as described in its README.
            </p>
          </div>
        )}

        <div className="mt-5 rounded-md bg-indigo-500/10 p-3 ring-1 ring-inset ring-indigo-500/20">
          <div className="flex items-start justify-between gap-3">
            <p className="text-sm font-medium text-white">Source token</p>
            <button
              type="button"
              onClick={onCopyToken}
              className={buttonClass({ variant: "ghost", size: "sm", className: "p-2" })}
              aria-label="Copy token"
              title="Copy token"
            >
              {tokenCopied ? <CheckIcon className="h-5 w-5 text-green-400" /> : <CopyIcon className="h-5 w-5" />}
            </button>
          </div>
          <code className="mt-1 block font-mono text-sm break-all text-indigo-300">{token}</code>
        </div>
      </div>
    </div>
  );
}
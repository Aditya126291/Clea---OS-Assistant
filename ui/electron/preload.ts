import { contextBridge, ipcRenderer } from "electron";

contextBridge.exposeInMainWorld("cleaDesktop", {
  isElectron: true,
  getConnection: () => ipcRenderer.invoke("clea:get-connection"),
  getAutoLaunch: () => ipcRenderer.invoke("clea:get-auto-launch"),
  setAutoLaunch: (enabled: boolean) => ipcRenderer.invoke("clea:set-auto-launch", Boolean(enabled)),
  startDaemon: () => ipcRenderer.invoke("clea:start-daemon"),
  saveFile: (defaultPath: string, content: string) =>
    ipcRenderer.invoke("clea:save-file", { defaultPath, content }),
  pickFolder: () => ipcRenderer.invoke("clea:pick-folder"),
  pickFiles: () => ipcRenderer.invoke("clea:pick-files"),
  onQuickAskFocus: (callback: () => void) => {
    const handler = () => callback();
    ipcRenderer.on("clea:quick-ask-focus", handler);
    return () => ipcRenderer.removeListener("clea:quick-ask-focus", handler);
  },
  closeQuickAsk: () => ipcRenderer.send("clea:close-quick-ask"),
});

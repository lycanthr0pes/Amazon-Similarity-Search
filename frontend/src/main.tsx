import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "@fontsource-variable/noto-sans-jp";
import "./global.css";
import ConnectedApp from "./ConnectedApp";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <ConnectedApp />
  </StrictMode>,
);

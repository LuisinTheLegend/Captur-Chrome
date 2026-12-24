/* Captur microphone permission helper page */

const statusEl = document.getElementById("status");
const btn = document.getElementById("btn-request");

async function requestMic() {
  btn.disabled = true;
  statusEl.className = "status";
  statusEl.textContent = "Aguardando permissão do microfone no Chrome...";
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    stream.getTracks().forEach((track) => track.stop());
    statusEl.className = "status ok";
    statusEl.textContent = "Microfone autorizado! Esta aba fechará automaticamente...";
    setTimeout(() => window.close(), 1500);
  } catch (err) {
    statusEl.className = "status error";
    const name = err && err.name ? err.name : "";
    if (name === "NotAllowedError" || name === "PermissionDeniedError") {
      statusEl.textContent =
        "Permissão negada. Clique no ícone de cadeado/configurações na barra de endereço para liberar o microfone e tente novamente.";
    } else if (name === "NotFoundError") {
      statusEl.textContent = "Nenhum microfone encontrado neste computador.";
    } else {
      statusEl.textContent = `Não foi possível acessar o microfone: ${(err && err.message) || name}`;
    }
    btn.disabled = false;
  }
}

btn.addEventListener("click", requestMic);
document.addEventListener("DOMContentLoaded", requestMic);

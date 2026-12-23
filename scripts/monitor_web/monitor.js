// El token (modo con token) llega en la URL una sola vez: se guarda en esta pestaña (sessionStorage), se quita de
// la barra de direcciones y del historial, y desde ahí viaja en la cabecera X-Token, nunca en la URL de las llamadas.
const Q = new URLSearchParams(location.search); let T = Q.get("t");
try {
  if (T) { sessionStorage.setItem("geovic_t", T); Q.delete("t"); history.replaceState(null, "", location.pathname + (Q.toString() ? "?" + Q : "")); }
  else T = sessionStorage.getItem("geovic_t");
} catch(e) {}
const H = extra => Object.assign({}, T ? {"X-Token": T} : {}, extra);
const URL_API = "/api/estado";
const NS = "http://www.w3.org/2000/svg";
const ico = n => { const s = document.createElementNS(NS, "svg"); s.setAttribute("class", "ic"); const u = document.createElementNS(NS, "use"); u.setAttribute("href", "#i-" + n); s.append(u); return s; };
const E = {pendiente:{t:"Pendiente",i:"clock"}, marcada:{t:"Marcada",i:"check"}, confirmada:{t:"Confirmada",i:"check2"}, no_confirmada:{t:"NO confirmada",i:"warn"}, vencida:{t:"VENCIDA",i:"bad"}};
const NIV = {ok:{t:"Todo en orden",i:"ok",c:"#1a7f45"}, aviso:{t:"Atención",i:"warn",c:"#d98b00"}, critico:{t:"CRÍTICO",i:"bad",c:"#d92d20"}};
let sonido = false, ultimoNivel = "ok", ctx = null;
// Tabla de empleados: orden elegido (se recuerda en este navegador), última lectura (para repintar al cambiar el orden
// sin esperar 5 s) y si la sección "Inactivos" está abierta (empieza plegada).
let ULTIMO = null, ordenSel = "prioridad", inactAbierto = false;
try { const g = localStorage.getItem("geovic_orden"); if (["prioridad", "id", "nombre", "hora"].includes(g)) ordenSel = g; } catch(e) {}
// Memoria de la lectura anterior, para animar solo lo que cambió. En la primera carga nada destella.
const PREV = {est:{}, act:new Set(), num:{}, arco:{}}; let primera = true;
const REDUCIR = matchMedia("(prefers-reduced-motion: reduce)").matches;
const ESTADO_COLOR = {confirmada:"ok", marcada:"ok", vencida:"mal", no_confirmada:"mal"};
// Cuenta desde el valor anterior hasta el nuevo (600 ms, frenando al final). Sin movimiento si no cambió o si se pidió reducirlo.
function contar(nodo, clave, destino){
  const desde = PREV.num[clave] === undefined ? 0 : PREV.num[clave]; PREV.num[clave] = destino;
  nodo.textContent = String(destino);
  if (REDUCIR || desde === destino) return;
  const t0 = performance.now();
  const paso = ahora => { const k = Math.min(1, (ahora - t0) / 600), e = 1 - Math.pow(1 - k, 3);
    nodo.textContent = String(Math.round(desde + (destino - desde) * e));
    if (k < 1 && nodo.isConnected) requestAnimationFrame(paso); else nodo.textContent = String(destino); };
  requestAnimationFrame(paso);
}
const el = (t, c, x) => { const n = document.createElement(t); if (c) n.className = c; if (x !== undefined) n.textContent = x; return n; };
const con = (n, ...h) => { n.append(...h); return n; };
function pitar(){ try{ ctx = ctx || new (window.AudioContext||window.webkitAudioContext)(); const o=ctx.createOscillator(), g=ctx.createGain(); o.connect(g); g.connect(ctx.destination); o.frequency.value=880; g.gain.value=.15; o.start(); o.stop(ctx.currentTime+.4);}catch(e){} }
// Anillo de avance por jornada (entradas / salidas): un arco por estado, en el orden de ORDEN_ARCO. Cada arco nace con su
// tamaño anterior y pasa al nuevo en el siguiente cuadro (transición CSS); en el centro, cuántos están hechos (marcada o confirmada).
const ARCO_R = 52, ARCO_C = 2 * Math.PI * 52, ORDEN_ARCO = ["confirmada","marcada","pendiente","no_confirmada","vencida"];
function donut(k, cuentas){
  const mapa = Object.fromEntries(cuentas), total = cuentas.reduce((s, [,n]) => s + n, 0);
  const caja = el("div","donut"), svg = document.createElementNS(NS, "svg"); svg.setAttribute("viewBox", "0 0 120 120"); svg.setAttribute("aria-hidden", "true");
  const circulo = clase => { const c = document.createElementNS(NS, "circle"); c.setAttribute("class", clase); c.setAttribute("cx", 60); c.setAttribute("cy", 60); c.setAttribute("r", ARCO_R); return c; };
  svg.append(circulo("pista"));
  let inicio = 0;
  ORDEN_ARCO.concat(Object.keys(mapa).filter(e => !ORDEN_ARCO.includes(e))).forEach(e => {
    const n = mapa[e]; if (!n) return;
    const desde = inicio, largo = Math.max(0, n / total * ARCO_C - (cuentas.length > 1 ? 3 : 0)), c = circulo("arco " + e), ant = PREV.arco[k+e] || {largo:0, inicio:desde};
    PREV.arco[k+e] = {largo:largo, inicio:desde};
    const poner = (l, i) => { c.style.strokeDasharray = l + " " + ARCO_C; c.style.strokeDashoffset = String(-i); };
    if (REDUCIR) poner(largo, desde); else { poner(ant.largo, ant.inicio); requestAnimationFrame(() => requestAnimationFrame(() => poner(largo, desde))); }
    svg.append(c); inicio += n / total * ARCO_C;
  });
  const centro = el("div","centro"), num = el("b"), hechas = (mapa.confirmada || 0) + (mapa.marcada || 0);
  contar(num, k+":hechas", hechas);
  centro.append(num, el("small","", total ? "de " + total : "sin jornada")); caja.append(svg, centro);
  return caja;
}
const HUES = [212, 232, 262, 292, 328, 352, 172, 192];   // azules, violetas, rosas y verdes azulados: todos dejan leer las iniciales en blanco
function avatar(f){
  const nombre = String(f.nombre || f.id || "?").trim(), ini = nombre.split(/\s+/).slice(0, 2).map(p => p[0]).join("").toUpperCase() || "?";
  let h = 0; for (const ch of String(f.id || nombre)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  const a = el("span","av", ini); a.style.setProperty("--h", HUES[h % HUES.length]); a.setAttribute("aria-hidden", "true"); return a;
}
// Tema: automático (el del sistema), claro u oscuro. Se recuerda en este navegador y se aplica con data-tema en <html>.
const TEMAS = [["auto","Tema: automático"], ["claro","Tema: claro"], ["oscuro","Tema: oscuro"]];
let temaN = 0; try { temaN = Math.max(0, TEMAS.findIndex(t => t[0] === localStorage.getItem("geovic_tema"))); } catch(e) {}
function aplicarTema(){
  const [v, txt] = TEMAS[temaN];
  if (v === "auto") document.documentElement.removeAttribute("data-tema"); else document.documentElement.setAttribute("data-tema", v);
  document.querySelector("#tema span").textContent = txt;
  try { localStorage.setItem("geovic_tema", v); } catch(e) {}
}
document.getElementById("tema").onclick = () => { temaN = (temaN + 1) % TEMAS.length; aplicarTema(); };
aplicarTema();
const selOrden = document.getElementById("orden"); selOrden.value = ordenSel;
selOrden.onchange = () => { ordenSel = selOrden.value; try { localStorage.setItem("geovic_orden", ordenSel); } catch(e) {} if (ULTIMO) pintar(ULTIMO); };
// Historial de marcajes (auditoría): matriz empleado × día con la hora de cada clic del programador, resumen por empleado
// (mediana, variación típica, rango) y exportación a CSV. Se carga al abrir el panel y se refresca cada minuto mientras está abierto.
let histDatos = null, histAccion = "entrada";
const DIAS_SEM = ["D","L","M","M","J","V","S"], h$ = id => document.getElementById(id);
async function cargarHist(){
  if (!h$("histbox").open) return;
  try {
    const r = await fetch("/api/historial?dias=" + encodeURIComponent(h$("hist-dias").value), {cache:"no-store", headers:H()});
    if (r.status === 401) { h$("hist-msg").textContent = "Falta el token."; return; }
    histDatos = await r.json(); h$("hist-msg").textContent = ""; pintarHist();
  } catch(e) { h$("hist-msg").textContent = "No se pudo cargar el historial."; }
}
function pintarHist(){
  const d = histDatos, cab = h$("hist-cab"), cuerpo = h$("hist-filas"); cab.replaceChildren(); cuerpo.replaceChildren();
  if (!d || d.error) { h$("hist-pie").textContent = d && d.error ? d.error : ""; return; }
  const stats = h$("hist-stats"); stats.replaceChildren();
  for (const f of d.estadisticas || []) {
    const valores = [f.fecha, f.confirmadas+" / "+f.consultas, f.porcentaje == null ? "—" : f.porcentaje+"%",
      f.login_ms == null ? "—" : f.login_ms+" ms", f.errores, f.alertas];
    stats.append(con(el("tr"), ...valores.map(v => el("td","",v))));
  }
  const f0 = el("tr"); f0.append(el("th","","Empleado"));
  d.dias.forEach(dia => { const f = new Date(dia + "T12:00:00"); f0.append(el("th","", String(f.getDate()).padStart(2,"0") + "/" + String(f.getMonth() + 1).padStart(2,"0") + " " + DIAS_SEM[f.getDay()])); });
  ["Mediana","Típica","Rango"].forEach(t => f0.append(el("th","",t))); cab.append(f0);
  d.empleados.forEach(e => {
    const m = e.marcas[histAccion] || {}, r = e.resumen[histAccion], tr = el("tr"), t1 = el("td");
    t1.append(el("div","nombre",e.nombre), el("div","small", e.id + (e.activo ? "" : " · inactivo"))); tr.append(t1);
    d.dias.forEach(dia => {
      const x = m[dia], td = el("td", x ? ((x.raro ? "h-raro" : "") + (x.origen === "portal" ? " h-portal" : "")).trim() : "h-vacio", x ? x.hora : "·");
      if (x) td.title = "origen: " + (x.origen || "?") + " · " + (x.desvio_s > 0 ? "+" : "") + x.desvio_s + " s respecto a su mediana";
      tr.append(td);
    });
    tr.append(el("td","h-res", r ? r.mediana : "—"), el("td","h-res", r ? "±" + r.tipica_s + " s" : "—"), el("td","h-res", r ? r.rango_s + " s" : "—"));
    cuerpo.append(tr);
  });
  const raros = d.empleados.reduce((s, e) => s + ((e.resumen[histAccion] || {}).raros || 0), 0);
  h$("hist-pie").textContent = "Hora del clic del programador (el portal guarda la suya, con ~1 s de margen: el registro que vale es el del portal). Resaltado: a más de "
    + d.umbral_s + " s de la mediana del empleado" + (raros ? " (" + raros + " en esta vista)" : "") + ". Cursiva = marcado desde el portal.";
}
function exportarCsv(){
  if (!histDatos || histDatos.error) return;
  const filas = [["id","nombre","accion","fecha","hora","origen","desvio_s_vs_mediana"]];
  histDatos.empleados.forEach(e => ["entrada","salida"].forEach(a => Object.entries(e.marcas[a] || {}).forEach(([dia, x]) => filas.push([e.id, e.nombre, a, dia, x.hora, x.origen, x.desvio_s]))));
  descargarTabla(filas, "marcajes");
}
h$("stats-csv").onclick = () => {
  if (!histDatos || !histDatos.estadisticas) return;
  const claves = ["fecha","consultas","confirmadas","porcentaje","login_ms","errores","alertas"];
  descargarTabla([claves,...histDatos.estadisticas.map(f => claves.map(k => f[k]))], "estadisticas");
};
function descargarTabla(filas, nombre){
  const celda = v => { let s = String(v === null || v === undefined ? "" : v); if (/^[=+\-@]/.test(s)) s = "'" + s; return '"' + s.replace(/"/g, '""') + '"'; };   // sin fórmulas en Excel
  const blob = new Blob(["﻿" + filas.map(f => f.map(celda).join(",")).join("\r\n")], {type:"text/csv;charset=utf-8"});
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = nombre + "_" + new Date().toISOString().slice(0, 10) + ".csv";
  document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 2000);
}
h$("histbox").ontoggle = cargarHist; h$("hist-dias").onchange = cargarHist; h$("h-csv").onclick = exportarCsv;
["entrada","salida"].forEach(a => h$("h-" + a).onclick = () => { histAccion = a; ["entrada","salida"].forEach(b => h$("h-" + b).setAttribute("aria-pressed", String(b === a))); pintarHist(); });
setInterval(cargarHist, 60000);
document.getElementById("snd").onclick = () => { sonido = !sonido; const b = document.getElementById("snd"); b.replaceChildren(ico(sonido ? "bell" : "bell-off"), el("span","", sonido ? "Sonido encendido" : "Sonido apagado")); if (sonido) pitar(); };
function insignia(estado){ const e = E[estado] || {t:estado, i:null}; return con(el("span","b "+estado), ...(e.i ? [ico(e.i)] : []), e.t); }
function favicon(c){ document.getElementById("fav").href = "data:image/svg+xml," + encodeURIComponent("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'><circle cx='8' cy='8' r='7' fill='" + c + "'/></svg>"); }
function celda(a, clave){
  const td = el("td");
  if (!a) { td.append(el("span","na","—")); return td; }
  const antes = PREV.est[clave]; PREV.est[clave] = a.estado;
  if (!primera && antes !== undefined && antes !== a.estado) td.className = "cambio-" + (ESTADO_COLOR[a.estado] || "neutro");
  td.append(insignia(a.estado));
  if (a.duplicada) td.append(" ", el("span","dup","×"+a.exitos+" duplicada"));
  const l = el("div","small"); let t = "programada " + (a.programada || "?");
  if (a.hora) t += " · marcó " + a.hora + (a.origen === "portal" ? " (detectada en el portal)" : "");
  if (a.detalle) t += " · " + a.detalle;
  l.textContent = t; td.append(l); return td;
}
let ultimaListaInc = "";
h$("filtro-casos").onchange = () => { if (ULTIMO) pintarOperativo(ULTIMO.operativo, ULTIMO.programador.vivo); };
function pintarOperativo(o, vivo){
  if (!o) return;
  const s = o.salud, partes = [];
  if (s.paquete) partes.push("Paquete "+s.paquete);
  if (s.cpu != null) partes.push("CPU "+s.cpu+"%", "RAM "+s.ram+"%", s.libre+" GB libres");
  if (vivo) partes.push("Sandbox solicitado: "+(s.sandbox == null ? "sin datos" : s.sandbox ? "sí" : "no"),
    "Señal: "+(s.vida || "sin datos"), "Conciliación: "+(s.conciliacion || "sin datos"));
  else partes.push("Sin latido reciente");
  h$("salud").textContent = partes.join(" · ");
  const casos = o.casos, abiertos = casos.filter(c => !c.cierre);
  h$("inc-cuenta").textContent = o.error || (abiertos.length+" por resolver · "+abiertos.filter(c=>c.revision).length+
    " en revisión · "+o.pendientes+" avisos pendientes");
  const filtro = h$("filtro-casos").value;
  const huella = filtro + JSON.stringify(casos);
  if (huella === ultimaListaInc) {
    for (const celda of h$("inc-filas").querySelectorAll("[data-inicio]")) {
      celda.textContent = Math.max(0,Math.floor((new Date(ULTIMO.ahora)-new Date(celda.dataset.inicio))/60000))+" min";
    }
    return;
  }
  ultimaListaInc = huella;
  const tabla = h$("inc-filas"); tabla.replaceChildren();
  for (const c of casos){
    if (filtro === "abiertos" && c.cierre || filtro === "cerrados" && !c.cierre) continue;
    const minutos = Math.max(0, Math.floor((new Date(c.cierre || ULTIMO.ahora) - new Date(c.creado))/60000));
    const celda = el("td");
    if (!c.cierre) {
      if (!c.revision) {
        const b = el("button","","Revisar");
        b.onclick = () => accion("revisar",false,{numero:c.id});
        celda.append(b);
      }
      const sel = el("select");
      sel.setAttribute("aria-label","Resultado del caso "+c.id);
      for (const v of ["verificado","corregido","descartado"]) sel.append(new Option(v,v));
      const b = el("button","","Resolver");
      b.onclick = () => {
        if (confirm("¿Cerrar el caso #"+c.id+" como "+sel.value+"?"))
          accion("resolver",false,{numero:c.id,solucion:sel.value});
      };
      celda.append(sel,b);
    }
    const estado = c.cierre ? c.solucion+" · "+c.cierre.replace("T"," ") : c.revision ? "En revisión" : "Abierta";
    const duracion = el("td","",minutos+" min");
    if (!c.cierre) duracion.dataset.inicio = c.creado;
    tabla.append(con(el("tr"),el("td","",c.creado.replace("T"," ")),el("td","","#"+c.id+" · "+c.empleado),
      el("td","",c.accion+" · "+c.motivo),el("td","",estado),duracion,celda));
  }
}
function pintar(d){
  const cab = document.getElementById("cab"), tit = document.getElementById("titulo");
  if (d.error){ tit.textContent = "Error: " + d.error; return; }
  ULTIMO = d;
  pintarOperativo(d.operativo, d.programador.vivo);
  const nv = NIV[d.nivel] || NIV.ok; cab.className = "estado " + d.nivel + (!primera && d.nivel !== ultimoNivel ? " nivelcambio" : "");
  document.getElementById("cab-ic").replaceChildren(ico(nv.i)); tit.textContent = nv.t;
  document.getElementById("sub").textContent = new Date(d.ahora).toLocaleString("es-CO", {dateStyle:"full", timeStyle:"short"});
  const ms = document.getElementById("msgs"); ms.replaceChildren();
  d.mensajes.forEach(m => ms.append(con(el("li", m.nivel), ico(m.nivel === "critico" ? "bad" : m.nivel === "aviso" ? "warn" : "ok"), m.texto)));
  document.title = (d.nivel === "ok" ? "" : "[" + nv.t + "] ") + "GeoVic · Monitor"; favicon(nv.c);
  if (d.nivel === "critico" && ultimoNivel !== "critico" && sonido) pitar();
  ultimoNivel = d.nivel;

  const p = d.programador, g = document.getElementById("prog"); g.replaceChildren();
  const kv = (k, v, c, i) => { const x = el("div","kpi"); x.append(el("b","",k), con(el("span", c || ""), ...(i ? [ico(i)] : []), v)); g.append(x); };
  kv("Estado", p.vivo ? "Vivo" : "Sin latido", p.vivo ? "okc" : "error", p.vivo ? "ok" : "bad");
  kv("Último latido", p.edad_seg === null ? "—" : "hace " + p.edad_seg + " s");
  kv("Scheduler", p.scheduler_ok === true ? "Responde" : p.scheduler_ok === false ? "NO responde" : (p.fase || "—"), p.scheduler_ok === false ? "error" : p.scheduler_ok ? "okc" : "", p.scheduler_ok === true ? "check" : p.scheduler_ok === false ? "bad" : "");
  kv("Instancias", p.instancias === null ? "?" : String(p.instancias), p.instancias > 1 ? "aviso" : "", p.instancias > 1 ? "warn" : "");
  kv("PID", p.pid || "—"); kv("Arranques hoy", String(p.arranques_hoy));

  const r = document.getElementById("resumen"); r.replaceChildren();
  ["entrada","salida"].forEach(k => {
    const bloque = el("div"), lado = el("div","lado"), cuentas = Object.entries(d.resumen[k]).filter(([,n]) => n > 0);
    lado.append(con(el("h3"), (k === "entrada" ? "Entradas" : "Salidas") + " ", el("small","","(" + d.resumen.empleados + " empleados)")));
    const chips = el("div","chips"); cuentas.forEach(([e,n]) => { const num = el("span"); contar(num, k+":"+e, n); chips.append(con(insignia(e), " ", num)); });
    lado.append(chips); bloque.append(donut(k, cuentas), lado); r.append(bloque);
  });
  document.getElementById("alertas").textContent = "Alertas hoy: " + d.alertas.total + (d.alertas.total ? " · " + Object.entries(d.alertas.por_usuario).map(([n,c]) => n + " " + c).join(", ") : "");

  // Grupos: "activo" (debe marcar hoy), "ausente" (vacaciones, licencia, cubierto por otro: vuelve solo) e "inactivo"
  // (desactivado en employees.json, o desactivado/retirado desde el monitor: sin fecha de vuelta). Los anillos de arriba
  // cuentan solo a los activos, así que la tabla principal ya coincide con ellos.
  const hoy = String(d.ahora).slice(0,10);
  const vigente = n => n.desde <= hoy && (!n.hasta || n.hasta >= hoy);
  const grupoDe = f => {
    if (f.activo === false || f.dia === "desactivado") return "inactivo";
    if ((f.novedades || []).some(n => vigente(n) && (n.tipo === "desactivado" || n.tipo === "retiro"))) return "inactivo";
    return String(f.dia || "").startsWith("ausente") ? "ausente" : "activo";
  };
  const conProblema = f => !!(f.entrada && (f.entrada.estado === "vencida" || f.entrada.estado === "no_confirmada"));
  const horaDe = f => String(f.entrada && f.entrada.programada);
  const porId = (a, b) => String(a.id || a.nombre).localeCompare(String(b.id || b.nombre), "es", {numeric:true});   // emp2 antes que emp10
  const ORDENES = {
    prioridad: (a, b) => (conProblema(a) ? 0 : 1) - (conProblema(b) ? 0 : 1) || horaDe(a).localeCompare(horaDe(b)) || porId(a, b),
    id: porId,
    nombre: (a, b) => String(a.nombre).localeCompare(String(b.nombre), "es", {sensitivity:"base"}) || porId(a, b),
    hora: (a, b) => horaDe(a).localeCompare(horaDe(b)) || porId(a, b),
  };
  const grupos = {activo:[], ausente:[], inactivo:[]};
  d.empleados.forEach(f => grupos[grupoDe(f)].push(f));
  Object.values(grupos).forEach(g => g.sort(ORDENES[ordenSel] || ORDENES.prioridad));
  // Fuera del orden "Prioridad" un problema podría quedar abajo: el contador lo mantiene a la vista.
  const nProb = d.empleados.filter(conProblema).length, pb = document.getElementById("orden-prob");
  pb.hidden = !(ordenSel !== "prioridad" && nProb); pb.textContent = nProb + " con problema";
  const tb = document.getElementById("filas"); tb.replaceChildren();
  const filaEmp = (f, grupo) => {
    const tr = el("tr", [conProblema(f) ? "f-crit" : "", grupo === "ausente" ? "f-aus" : "", grupo === "inactivo" ? "f-inact" : ""].filter(Boolean).join(" "));
    const t1 = el("td"), caja = el("div","emp"), info = el("div","emp-txt");
    const sub = el("div","sub-emp");   // id · día, y a su lado las acciones (una línea menos por fila)
    sub.append(el("div","small", (f.id ? f.id + " · " : "") + (f.dia === "desactivado" ? "desactivado en employees.json (se reactiva a mano)" : f.dia)));
    info.append(el("b","",f.nombre), sub);
    caja.append(avatar(f), info); t1.append(caja);
    if (f.reemplazo) info.append(con(el("div","nov"), el("span","b rem", f.reemplazo)));
    (f.novedades || []).forEach(n => {
      const fila = con(el("div","nov"), el("span","b", textoNov(n)));
      if (puedeEditar) { const b = el("button","mini", n.desde < hoy ? "Reactivar" : "Quitar"); b.type = "button"; b.onclick = () => terminarNov(f, n, hoy); fila.append(b); }
      info.append(fila);
    });
    if (puedeEditar) {
      const acc = el("div","nov");
      if (f.dia !== "desactivado") { const b = el("button","mini","+ Novedad"); b.type = "button"; b.onclick = () => abrirNov(f); acc.append(b); }
      const bn = el("button","mini","Editar nombre"); bn.type = "button"; bn.onclick = () => abrirNom(f); acc.append(bn);
      sub.append(acc);
    }
    const clave = f.id || f.nombre;
    tr.append(t1, celda(f.entrada, clave + ":entrada"), celda(f.salida, clave + ":salida"));
    const tl = el("td");
    if (f.login) { tl.append(con(el("span", f.login.ok ? "okc" : "error"), ico(f.login.ok ? "check" : "x"), " " + f.login.hora + (f.login.ok ? "" : " " + (f.login.motivo || ""))));
      if (f.fallos_login) tl.append(el("div","small", f.fallos_login + " fallo(s) hoy")); } else tl.append(el("span","na","sin eventos"));
    tr.append(tl);
    return tr;
  };
  const cabeza = (texto, cuenta, plegable, abierto) => {
    const tr = el("tr","grupo"), td = el("td"); td.colSpan = 4;
    if (plegable) {
      const b = el("button","mini", (abierto ? "▾ " : "▸ ") + texto + " (" + cuenta + ")"); b.type = "button"; b.setAttribute("aria-expanded", String(abierto));
      b.onclick = () => { inactAbierto = !inactAbierto; pintar(ULTIMO); }; td.append(b);
    } else td.append(texto + " (" + cuenta + ")");
    tr.append(td); return tr;
  };
  grupos.activo.forEach(f => tb.append(filaEmp(f, "activo")));
  if (grupos.ausente.length) { tb.append(cabeza("Ausentes hoy", grupos.ausente.length, false)); grupos.ausente.forEach(f => tb.append(filaEmp(f, "ausente"))); }
  if (grupos.inactivo.length) { tb.append(cabeza("Inactivos", grupos.inactivo.length, true, inactAbierto)); if (inactAbierto) grupos.inactivo.forEach(f => tb.append(filaEmp(f, "inactivo"))); }

  const a = document.getElementById("act"); a.replaceChildren();
  const vistas = new Set();
  d.actividad.forEach(x => { const k = x.hora + "|" + x.nombre + "|" + x.texto; vistas.add(k);
    const li = el("li", [x.nivel, !primera && !PREV.act.has(k) ? "nuevo" : ""].filter(Boolean).join(" "));
    li.append(el("span","h",x.hora), el("span","n",x.nombre), el("span","",x.texto)); a.append(li); });
  PREV.act = vistas;
  document.getElementById("ult").textContent = "última lectura " + new Date().toLocaleTimeString("es-CO");
  primera = false;
}
async function ciclo(){
  try { const r = await fetch(URL_API, {cache:"no-store", headers:H()}); if (r.status === 401) { document.getElementById("titulo").textContent = "Falta el token: abre la página con ?t=…"; return; } pintar(await r.json()); }
  catch(e){ document.getElementById("titulo").textContent = "Sin conexión con el monitor"; document.getElementById("cab").className = "estado critico"; document.getElementById("cab-ic").replaceChildren(ico("bad")); }
}
const TXT = {reiniciar:"reiniciar", detener:"DETENER (no marcará nada hasta que lo inicies)", iniciar:"iniciar"};
async function accion(nombre, forzar, datos={}){
  const msg = document.getElementById("ctlmsg"), botones = [...document.querySelectorAll("#ctl button")];
  botones.forEach(b => b.disabled = true); msg.textContent = "Trabajando… (puede tardar unos segundos)";
  try {
    const r = await fetch("/api/accion", {method:"POST",
      headers:H({"Content-Type":"application/json","X-GeoVic-Accion":"1"}), body: JSON.stringify({...datos, accion:nombre, forzar:!!forzar})});
    const d = await r.json();
    if (r.status === 409 && d.bloqueado && !forzar) {
      msg.textContent = "";
      if (confirm(d.mensaje + "\n\nReiniciar ahora puede dejar ese marcaje a medias o sin confirmar.\n¿Hacerlo de todos modos?")) return accion(nombre, true);
    } else msg.textContent = (d.ok ? "Listo: " : "Error: ") + d.mensaje;
  } catch(e){ msg.textContent = "Error: no se pudo contactar con el monitor."; }
  botones.forEach(b => b.disabled = false); ciclo();
}
for (const n of ["reiniciar","detener","iniciar"]) document.getElementById("b-"+n).onclick = () => { if (confirm("¿Seguro que quieres " + TXT[n] + " el programador?")) accion(n, false); };
let pendientes = [];
document.getElementById("b-marcar").onclick = () => {
  const lista = pendientes.map(p => "• " + p.nombre + " — " + p.accion).join("\n");
  if (confirm("Se intentará marcar:\n\n" + lista + "\n\nSolo se hace clic si el portal ofrece ese botón (si ya está marcado, no se duplica).\n¿Continuar?")) accion("marcar_pendientes", false);
};
// --- Novedades: vacaciones, desactivar, retiro (solo desde este equipo, igual que los botones) ---
let puedeEditar = false, empNov = null, empNom = null;
async function enviarNom(cuerpo){
  const r = await fetch("/api/accion", {method:"POST",
    headers:H({"Content-Type":"application/json","X-GeoVic-Accion":"1"}), body: JSON.stringify({accion:"nombre", ...cuerpo})});
  return r.json();
}
function abrirNom(f){
  empNom = f;
  document.getElementById("nom-tit").textContent = "Editar nombre · " + f.id;
  document.getElementById("nom-id").textContent = f.nombre_original ? "Nombre en employees.json: " + f.nombre_original : "";
  document.getElementById("nom-texto").value = f.nombre || "";
  document.getElementById("nom-msg").textContent = "";
  document.getElementById("nom-restablecer").hidden = !f.nombre_original;
  document.getElementById("nom").showModal();
  const t = document.getElementById("nom-texto"); t.focus(); t.select();
}
document.getElementById("nom-cancelar").onclick = () => document.getElementById("nom").close();
async function guardarNom(cuerpo){
  const msg = document.getElementById("nom-msg"), botones = document.querySelectorAll("#nom-form button");
  botones.forEach(b => b.disabled = true); msg.textContent = "Guardando…";
  try {
    const d = await enviarNom(cuerpo);
    if (d.ok) { document.getElementById("nom").close(); document.getElementById("ctlmsg").textContent = d.mensaje; ciclo(); }
    else msg.textContent = d.mensaje;
  } catch(e){ msg.textContent = "No se pudo contactar con el monitor."; }
  botones.forEach(b => b.disabled = false);
}
document.getElementById("nom-form").onsubmit = ev => { ev.preventDefault(); guardarNom({op:"guardar", emp_id:empNom.id, nombre:document.getElementById("nom-texto").value}); };
document.getElementById("nom-restablecer").onclick = () => { if (confirm("Volver al nombre de employees.json (" + empNom.nombre_original + ")?")) guardarNom({op:"restablecer", emp_id:empNom.id}); };
const fecha = s => s ? s.slice(8,10) + "/" + s.slice(5,7) + "/" + s.slice(0,4) : "";
function textoNov(n){
  if (n.tipo === "retiro") return "retiro: no marca desde " + fecha(n.desde);
  if (n.tipo === "desactivado") return "desactivado desde " + fecha(n.desde);
  return n.motivo + " " + fecha(n.desde) + (n.hasta ? " → " + fecha(n.hasta) : " → sin fecha de fin");
}
async function enviarNov(cuerpo, forzar){
  const r = await fetch("/api/accion", {method:"POST",
    headers:H({"Content-Type":"application/json","X-GeoVic-Accion":"1"}), body: JSON.stringify({accion:"novedad", forzar:!!forzar, ...cuerpo})});
  const d = await r.json();
  if (r.status === 409 && d.bloqueado && !forzar) {
    if (confirm(d.mensaje + "\n\n¿Guardar de todos modos?")) return enviarNov(cuerpo, true);
    return {ok:false, mensaje:"No se guardó nada."};
  }
  return d;
}
function mostrarCampos(){
  const t = document.querySelector("#nov-form input[name=tipo]:checked").value;
  document.getElementById("c-ausencia").hidden = t !== "ausencia";
  document.getElementById("c-retiro").hidden = t !== "retiro";
  document.getElementById("n-desde").required = t === "ausencia";
  document.getElementById("n-ultimo").required = t === "retiro";
}
document.querySelectorAll("#nov-form input[name=tipo]").forEach(r => r.onchange = mostrarCampos);
function abrirNov(f){
  empNov = f;
  const form = document.getElementById("nov-form"); form.reset();
  document.getElementById("nov-tit").textContent = "Novedad · " + f.nombre;
  document.getElementById("nov-msg").textContent = "";
  const hoy = new Date(); hoy.setMinutes(hoy.getMinutes() - hoy.getTimezoneOffset());
  document.getElementById("n-desde").value = hoy.toISOString().slice(0,10);
  mostrarCampos(); document.getElementById("nov").showModal();
}
document.getElementById("nov-cancelar").onclick = () => document.getElementById("nov").close();
document.getElementById("nov-form").onsubmit = async ev => {
  ev.preventDefault();
  const tipo = document.querySelector("#nov-form input[name=tipo]:checked").value, msg = document.getElementById("nov-msg");
  const cuerpo = {op:"agregar", emp_id:empNov.id, tipo, desde:document.getElementById("n-desde").value,
                  hasta:document.getElementById("n-hasta").value || null, motivo:document.getElementById("n-motivo").value,
                  ultimo_dia:document.getElementById("n-ultimo").value};
  if (tipo === "desactivado" && !confirm(empNov.nombre + " dejará de marcar desde HOY hasta que lo reactives. ¿Continuar?")) return;
  const g = document.getElementById("nov-guardar"); g.disabled = true; msg.textContent = "Guardando…";
  try {
    const d = await enviarNov(cuerpo, false);
    if (d.ok) { document.getElementById("nov").close(); document.getElementById("ctlmsg").textContent = d.mensaje; ciclo(); }
    else msg.textContent = d.mensaje;
  } catch(e){ msg.textContent = "No se pudo contactar con el monitor."; }
  g.disabled = false;
};
async function terminarNov(f, n, hoy){
  const enCurso = n.desde <= hoy;
  const txt = enCurso ? f.nombre + " vuelve a marcar desde HOY (" + textoNov(n) + ").\n\nSi ya pasó su hora de entrada, el programador la marcará en su próxima revisión horaria (hasta las 12:00)."
                      : "Quitar la novedad de " + f.nombre + ": " + textoNov(n) + ".";
  if (!confirm(txt + "\n\n¿Continuar?")) return;
  try { const d = await enviarNov({op:"terminar", id:n.id}, true); document.getElementById("ctlmsg").textContent = (d.ok ? "" : "Error: ") + d.mensaje; }
  catch(e){ document.getElementById("ctlmsg").textContent = "Error: no se pudo contactar con el monitor."; }
  ciclo();
}
async function cicloControl(){
  try {
    const r = await fetch("/api/control", {cache:"no-store", headers:H()}); const d = await r.json();
    if (puedeEditar !== !!d.permitido) { puedeEditar = !!d.permitido; ciclo(); }
    document.getElementById("ctl").hidden = !d.permitido;
    pendientes = d.pendientes || [];
    document.getElementById("vig").textContent = d.vigilante ? "Vigilante activo: reinicia el programador si se detiene solo" : "";
    const bm = document.getElementById("b-marcar"); bm.hidden = !pendientes.length;
    document.getElementById("t-marcar").textContent = "Marcar pendientes (" + pendientes.length + ")";
    ["reiniciar","detener"].forEach(n => document.getElementById("b-"+n).title = d.bloqueo ? "Ahora no conviene: " + d.bloqueo : "");
  } catch(e){}
}
async function cicloLog(){
  const caja = document.getElementById("logbox"); if (!caja.open) return;
  const pre = document.getElementById("logtxt");
  try {
    const f = document.getElementById("logsel").value;
    const r = await fetch("/api/log?f=" + f + "&n=300", {cache:"no-store", headers:H()});
    const d = await r.json(); const solo = document.getElementById("logsolo").checked;
    const abajo = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
    pre.replaceChildren();
    d.lineas.filter(l => !solo || /ERROR|WARNING|❌|⚠/.test(l)).forEach(l => {
      pre.append(el("div", /ERROR|❌/.test(l) ? "e" : /WARNING|⚠/.test(l) ? "w" : "", l));
    });
    if (!pre.childNodes.length) pre.textContent = "Sin líneas todavía hoy.";
    if (abajo) pre.scrollTop = pre.scrollHeight;
    document.getElementById("logarch").textContent = d.archivo || "";
  } catch(e){ pre.textContent = "No se pudo leer el log."; }
}
document.getElementById("logbox").addEventListener("toggle", cicloLog);
document.getElementById("logsel").onchange = cicloLog; document.getElementById("logsolo").onchange = cicloLog;
ciclo(); setInterval(ciclo, 5000); setInterval(cicloLog, 5000); cicloControl(); setInterval(cicloControl, 5000);

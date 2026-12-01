import { useSyncExternalStore } from 'react';
import { temporadaDe, textosTemporada } from '../utilidades/temporada';

/*
 * Decoración de temporada (Navidad). Igual que el tema de color, vive fuera
 * de React: localStorage + el atributo data-temporada de <html> + oyentes.
 *
 *  - Se activa sola según la fecha (utilidades/temporada.js); nadie tiene que
 *    acordarse de prenderla el 1 de diciembre ni de quitarla en enero.
 *  - Cada persona puede apagarla en su navegador desde la barra lateral.
 *  - El script de index.html aplica el atributo antes de pintar, para que la
 *    barra lateral no "salte" de color al cargar.
 *
 * Todo el CSS de la temporada está bajo :root[data-temporada="navidad"],
 * así fuera de temporada no queda ni una regla activa.
 */
const CLAVE = 'decoracionTemporada';
const oyentes = new Set();

function leerPreferencia() {
  try { return localStorage.getItem(CLAVE) === 'apagada' ? 'apagada' : 'activa'; } catch { return 'activa'; }
}

/** Pone o quita data-temporada en <html> según la fecha y la preferencia. */
export function aplicarTemporada(fecha = new Date()) {
  const temporada = leerPreferencia() === 'activa' ? temporadaDe(fecha) : null;
  const raiz = document.documentElement;
  if (temporada) raiz.dataset.temporada = temporada;
  else delete raiz.dataset.temporada;
}

function fijarPreferencia(valor) {
  try { localStorage.setItem(CLAVE, valor); } catch { /* solo en esta visita */ }
  aplicarTemporada();
  oyentes.forEach(avisar => avisar());
}

function suscribir(avisar) {
  oyentes.add(avisar);
  return () => oyentes.delete(avisar);
}

/**
 * { temporada, textos, enTemporada, activa, alternar }
 *   temporada:   'navidad' si hay que decorar ahora, si no null
 *   enTemporada: la fecha cae en temporada (aunque la persona la haya apagado)
 *   activa:      la persona quiere ver la decoración
 */
export default function useTemporada() {
  const preferencia = useSyncExternalStore(suscribir, leerPreferencia);
  const hoy = new Date();
  const enTemporada = temporadaDe(hoy) !== null;
  const activa = preferencia === 'activa';
  return {
    temporada: activa ? temporadaDe(hoy) : null,
    textos: activa ? textosTemporada(hoy) : null,
    enTemporada,
    activa,
    alternar: () => fijarPreferencia(activa ? 'apagada' : 'activa'),
  };
}

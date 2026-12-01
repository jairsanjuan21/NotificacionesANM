/**
 * Temporadas festivas: qué decoración corresponde a una fecha y con qué saludo.
 * Funciones puras (sin React ni navegador) para poder probarlas con cualquier fecha.
 */

/** Navidad va del 1 de diciembre al 6 de enero (Reyes), ambos incluidos. */
export function temporadaDe(fecha = new Date()) {
  const mes = fecha.getMonth();
  if (mes === 11 || (mes === 0 && fecha.getDate() <= 6)) return 'navidad';
  return null;
}

const MESES = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre'];

/**
 * Textos de la temporada para una fecha:
 *   saludo  → sobre el título de la Bandeja ("Felices fiestas y próspero 2027")
 *   rotulo  → antes del lema del inicio de sesión ("Felices fiestas")
 *   detalle → complemento del rótulo ("Diciembre 2026")
 * En enero el saludo pasa a ser de año nuevo.
 */
export function textosTemporada(fecha = new Date()) {
  if (temporadaDe(fecha) !== 'navidad') return null;
  const anio = fecha.getFullYear();
  if (fecha.getMonth() === 0) {
    return { saludo: `Feliz año ${anio}`, rotulo: 'Feliz año nuevo', detalle: `${MESES[0]} ${anio}` };
  }
  return { saludo: `Felices fiestas y próspero ${anio + 1}`, rotulo: 'Felices fiestas', detalle: `${MESES[11]} ${anio}` };
}

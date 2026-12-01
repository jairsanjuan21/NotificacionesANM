import { describe, expect, it } from 'vitest';
import { temporadaDe, textosTemporada } from '../temporada';

const dia = (a, m, d) => new Date(a, m - 1, d);

describe('temporadaDe', () => {
  it('es Navidad del 1 de diciembre al 6 de enero', () => {
    expect(temporadaDe(dia(2026, 12, 1))).toBe('navidad');
    expect(temporadaDe(dia(2026, 12, 24))).toBe('navidad');
    expect(temporadaDe(dia(2027, 1, 6))).toBe('navidad');
  });
  it('no decora fuera de esas fechas', () => {
    expect(temporadaDe(dia(2026, 11, 30))).toBeNull();
    expect(temporadaDe(dia(2027, 1, 7))).toBeNull();
    expect(temporadaDe(dia(2026, 7, 15))).toBeNull();
  });
});

describe('textosTemporada', () => {
  it('en diciembre desea un próspero año siguiente', () => {
    expect(textosTemporada(dia(2026, 12, 7))).toEqual({ saludo: 'Felices fiestas y próspero 2027', rotulo: 'Felices fiestas', detalle: 'Diciembre 2026' });
  });
  it('en enero cambia a año nuevo', () => {
    expect(textosTemporada(dia(2027, 1, 2)).saludo).toBe('Feliz año 2027');
  });
  it('fuera de temporada no hay textos', () => {
    expect(textosTemporada(dia(2026, 10, 1))).toBeNull();
  });
});

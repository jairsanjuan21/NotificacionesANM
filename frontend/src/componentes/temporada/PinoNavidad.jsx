/*
 * Pino de Navidad dibujado con curvas de nivel: cada nivel es un arco, como la
 * colina del logo. Las animaciones (los arcos se trazan de arriba abajo, la
 * estrella late y las esferas titilan) están en estilos/temporadas/navidad.css;
 * aquí solo se reparten los retrasos con la variable CSS --i.
 */

const FORMAS = {
  lateral: { niveles: 7, inicio: 40, paso: 20, base: 14, crece: 9, vista: '0 0 150 200', tronco: 'M75 176 v14' },
  login: { niveles: 8, inicio: 44, paso: 19, base: 12, crece: 8.6, vista: '0 0 150 210', tronco: 'M75 194 v12' },
};

// Posiciones de las esferas sobre los arcos (calculadas a mano para que caigan en la curva)
const ESFERAS = {
  lateral: [[66, 66], [88, 86], [58, 108], [96, 126], [70, 146], [110, 164], [44, 166]],
  login: [[68, 70], [86, 88], [60, 106], [94, 124], [66, 142], [108, 160], [46, 164], [84, 180]],
};

const ESTRELLA = 'M75 14l4.4 9 9.9 1.4-7.2 7 1.7 9.8L75 36.6 66.2 41.2l1.7-9.8-7.2-7 9.9-1.4z';

export default function PinoNavidad({ variante = 'lateral', className = '' }) {
  const f = FORMAS[variante];
  const arcos = Array.from({ length: f.niveles }, (_, i) => {
    const y = f.inicio + i * f.paso;
    const ancho = f.base + i * f.crece;
    return {
      d: `M${75 - ancho} ${y + 10} Q 75 ${y - 8} ${75 + ancho} ${y + 10}`,
      grueso: i % 3 === 0 ? 2 : 1.3,
      opacidad: 1 - i * (variante === 'login' ? 0.07 : 0.08),
    };
  });

  return (
    <svg className={`pino-navidad pino-${variante} ${className}`} viewBox={f.vista} aria-hidden="true">
      <defs>
        <radialGradient id={`halo-${variante}`}>
          <stop offset="0" stopColor="#F1D27E" stopOpacity=".55" />
          <stop offset="1" stopColor="#F1D27E" stopOpacity="0" />
        </radialGradient>
      </defs>
      <circle className="halo" cx="75" cy="27" r="26" fill={`url(#halo-${variante})`} />
      <g className="niveles">
        {arcos.map((a, i) => (
          <path key={i} d={a.d} pathLength="1" strokeWidth={a.grueso} opacity={a.opacidad} style={{ '--i': i }} />
        ))}
        <path d={f.tronco} pathLength="1" strokeWidth="2" style={{ '--i': f.niveles }} />
      </g>
      <g className="esferas">
        {ESFERAS[variante].map(([cx, cy], i) => (
          <circle key={i} cx={cx} cy={cy} r={variante === 'login' ? 2.4 : 2.6} style={{ '--i': i }} />
        ))}
      </g>
      <path className="estrella" d={ESTRELLA} />
    </svg>
  );
}

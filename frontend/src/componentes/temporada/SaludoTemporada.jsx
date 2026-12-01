import { Star } from 'lucide-react';
import useTemporada from '../../hooks/useTemporada';

/** Saludo corto de la temporada sobre el título de la Bandeja. Fuera de temporada no pinta nada. */
export default function SaludoTemporada() {
  const { textos } = useTemporada();
  if (!textos) return null;
  return (
    <p className="saludo-temporada">
      <Star size={13} aria-hidden="true" />
      {textos.saludo}
    </p>
  );
}

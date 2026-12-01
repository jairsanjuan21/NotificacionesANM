import { Sparkles } from 'lucide-react';
import useTemporada from '../../hooks/useTemporada';

/**
 * Prende o apaga la decoración navideña en este navegador.
 * Solo aparece cuando la fecha está en temporada; el resto del año no existe.
 */
export default function InterruptorDecoracion({ className = '' }) {
  const { enTemporada, activa, alternar } = useTemporada();
  if (!enTemporada) return null;
  return (
    <div className={`interruptor-decoracion ${className}`}>
      <span>Decoración navideña</span>
      <button type="button" role="switch" aria-checked={activa} onClick={alternar}
        title={activa ? 'Apagar la decoración' : 'Prender la decoración'} aria-label="Decoración navideña">
        <Sparkles size={14} />
        <span className="riel"><span className="perilla" /></span>
      </button>
    </div>
  );
}

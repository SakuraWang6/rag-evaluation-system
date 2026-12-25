import { useLocale } from '../i18n/context'
import type { EvaluationModelChoice } from '../productFlow'
import type { ModelOwner } from './profiles'
import type { SystemProfile } from '../types'

type RuntimeModelFieldsProps = {
  owner: ModelOwner
  binding: SystemProfile['model_binding']
  models: EvaluationModelChoice[]
  embeddings: EvaluationModelChoice[]
  generation: string
  embedding: string
  onModelChange: (value: string) => void
  onEmbeddingChange: (value: string) => void
}

export function RuntimeModelFields({
  owner, binding, models, embeddings, generation, embedding, onModelChange, onEmbeddingChange,
}: RuntimeModelFieldsProps) {
  const { t } = useLocale()
  if (owner === 'worker') return <p className="field-note">{t('product.wizard.workerManaged')}</p>
  if (owner === 'service') return <>
    <p className="field-note">{t('product.wizard.directModelBoundary')}</p>
    <p className="field-note">{t('product.wizard.directEmbeddingBoundary')}</p>
  </>

  const shared = binding === 'shared_ollama'
  const embeddingHint = shared && models.length ? 'product.wizard.selectModel' : 'product.wizard.detectModelsFirst'
  return <>
    <label>
      <span>{t('product.wizard.model')}</span>
      <select value={generation} onChange={(event) => onModelChange(event.target.value)} disabled={!models.length}>
        <option value="">{t(models.length ? 'product.wizard.selectModel' : 'product.wizard.detectModelsFirst')}</option>
        {models.map((item) => <option value={item.value} key={item.value}>{item.label}</option>)}
      </select>
      <small className="field-note">{t(shared ? 'product.wizard.sharedOllama' : 'product.wizard.modelSource')}</small>
    </label>
    <label>
      <span>{t('product.wizard.embedding')}</span>
      <select value={embedding} onChange={(event) => onEmbeddingChange(event.target.value)} disabled={!embeddings.length}>
        <option value="">{t(embeddings.length ? 'product.wizard.selectEmbedding' : embeddingHint)}</option>
        {embeddings.map((item) => <option value={item.value} key={item.value}>{item.label}</option>)}
      </select>
      <small className="field-note">{t('product.wizard.embeddingSource')}</small>
    </label>
  </>
}

"""Use the existing local PDF/Word engine with no automatic ownership inference."""
from context_document_engine import pdf, word
EXTENSIONS={'.pdf','.docx','.docm','.dotx','.dotm'}
def extract(path):
 r=pdf(path,[]) if path.suffix.lower()=='.pdf' else word(path)
 for x in r['metadata']+r['visible']:
  yield dict(field=x['key'],value=x['value'],source=x['source'],kind=x.get('type','text'))
 for x in r['warnings']:
  yield dict(field='Extraction note',value=x,source='extractor status')

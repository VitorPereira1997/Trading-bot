"""Preview an EUR XTB open-position export, without importing cash or quotes."""
import csv
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from io import BytesIO, StringIO
from zipfile import ZipFile

from openpyxl import load_workbook
from position_import_v1 import read_positions_csv
from xtb_cash_339 import normal, amount

HEADERS = ('product','ticker','category','type','volume','value','open price','open time (utc)')
KINDS = {'stock':'Ação','etf':'ETF','etn':'ETN'}

def read_xtb_positions(raw, instrument_identity, confirmed_eur=False):
    if not confirmed_eur:
        raise ValueError('Confirma que a moeda da conta XTB é EUR.')
    if not isinstance(raw,bytes) or not raw or len(raw)>4_000_000:
        raise ValueError('O ficheiro Excel está vazio ou excede 4 MB.')
    try:
        with ZipFile(BytesIO(raw)) as archive:
            files=archive.infolist()
            if len(files)>200 or sum(f.file_size for f in files)>24_000_000:
                raise ValueError('O ficheiro ultrapassa os limites de leitura.')
            for f in files:
                name=f.filename.lower()
                if f.flag_bits&1 or 'vbaproject' in name or name.startswith('xl/externallinks/'):
                    raise ValueError('Ficheiro encriptado, com macros ou ligações externas.')
                if name.endswith(('.xml','.rels')):
                    xml=archive.read(f).upper()
                    if any(mark in xml for mark in (b'\x00',b'<!DOCTYPE',b'<!ENTITY')):
                        raise ValueError('O ficheiro contém XML não suportado.')
        with _book(raw) as book:
            return _positions(book,instrument_identity)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('Não foi possível ler a folha de posições abertas deste Excel XTB.') from exc

from contextlib import contextmanager
@contextmanager
def _book(raw):
    book=load_workbook(BytesIO(raw),read_only=True,data_only=False,keep_links=False)
    try:
        yield book
    finally:
        book.close()

def _positions(book, identify):
    if 'Open Positions' not in book.sheetnames:
        raise ValueError('O Excel não contém a folha Open Positions.')
    sheet=book['Open Positions']
    sheet.reset_dimensions()
    header=None
    timestamp=None
    totals={}
    grouped={}
    lots=defaultdict(lambda:[Decimal(0),Decimal(0)])
    for number,cells in enumerate(sheet.iter_rows(max_col=40),1):
        if number>10025:
            raise ValueError('O Excel excede o limite de linhas de posições.')
        vals=tuple(c.value for c in cells)
        if not any(v is not None for v in vals):
            continue
        def value(i):
            if cells[i].data_type in ('f','e'):
                raise ValueError(f'Linha {number}: fórmula ou erro numa célula de posições.')
            return vals[i]
        if header is None:
            labels=tuple(normal(v) for v in vals)
            if set(HEADERS).issubset(labels):
                if any(labels.count(k)!=1 for k in HEADERS):
                    raise ValueError('O extrato tem cabeçalhos repetidos.')
                header={k:labels.index(k) for k in HEADERS}
            elif labels[0]=='data as of report generated':
                if timestamp is not None or not isinstance(value(1),datetime):
                    raise ValueError('A data de geração do extrato não é inequívoca.')
                timestamp=value(1)
            elif labels[1]=='open position value':
                product=labels[0]
                if product in totals or normal(value(3))!='eur':
                    raise ValueError('Valores agregados sem moeda EUR ou repetidos.')
                totals[product]=amount(value(2))
            if number>24:
                raise ValueError('Cabeçalho da folha de posições não reconhecido.')
            continue
        fields={k:value(i) for k,i in header.items()}
        ticker=str(fields['ticker'] or '').strip().upper()
        kind=normal(fields['category'])
        date=fields['open time (utc)']
        if not ticker or normal(fields['product'])!='my trades':
            raise ValueError(f'Linha {number}: posição sem ticker ou de um produto não suportado.')
        quantity,quote=amount(fields['volume']),amount(fields['value'])
        if quantity<=0 or quote<0:
            raise ValueError(f'Linha {number}: quantidade ou valor não suportado.')
        if not kind and isinstance(date,datetime):
            if normal(fields['type']) not in ('buy','long'):
                raise ValueError(f'Linha {number}: posição de detalhe não comprada.')
            lots[ticker][0]+=quantity
            lots[ticker][1]+=quote
            continue
        if kind not in KINDS or ticker in grouped or normal(fields['type']) not in ('','buy','long'):
            raise ValueError(f'Linha {number}: categoria, sentido ou ticker agregado não suportado.')
        cost=amount(fields['open price'])
        if cost<=0:
            raise ValueError(f'Linha {number}: preço médio em falta.')
        grouped[ticker]=(quantity,cost,quote,KINDS[kind],normal(fields['type']))
    if not grouped or timestamp is None or 'my trades' not in totals:
        raise ValueError('Faltam posições agregadas, data de geração ou total do extrato.')
    if any(v!=0 for k,v in totals.items() if k!='my trades'):
        raise ValueError('Este Excel inclui posições fora de My Trades; o total ficaria incompleto.')
    if any(not kind and k not in lots for k,(*_,kind) in grouped.items()):
        raise ValueError('Uma posição sem sentido no resumo precisa de detalhe de compra.')
    if lots and (set(lots)!=set(grouped) or any(
        lots[k][0]!=q or abs(lots[k][1]-v)>Decimal('0.01')
        for k,(q,_,v,_,_) in grouped.items()
    )):
        raise ValueError('As linhas de detalhe não coincidem com o resumo das posições.')
    total=sum((x[2] for x in grouped.values()),Decimal(0))
    if abs(total-totals['my trades'])>Decimal('0.01'):
        raise ValueError('A soma das posições não coincide com o total do extrato.')
    # Reuse the current Gestor validation. Never use account currency as instrument currency.
    buf=StringIO(newline='')
    out=csv.writer(buf)
    out.writerow(['Ticker XTB','Quantidade','Preço médio','Tipo instrumento','Origem'])
    for ticker,(q,c,_,kind,_) in grouped.items():
        out.writerow([ticker,format(q,'f'),format(c,'f'),kind,'Excel XTB'])
    parsed,_=read_positions_csv(buf.getvalue().encode(),identify)
    amounts={row['Ticker XTB']:float(grouped[ticker][2]) for row,ticker in zip(parsed,grouped)}
    return parsed, {'generated':timestamp.strftime('%d/%m/%Y %H:%M:%S'),
                    'value_eur':float(total),'reported_positions_eur':amounts}

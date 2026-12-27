"""
Adega — servidor Flask (cardápio + caixa + estoque + pedidos)
Bebida alcoólica e cigarro são +18: pedido com item maioridade só é
aceito com confirmação de maioridade, e a entrega/retirada exige
conferência de documento.

Padronizado no mesmo padrão do Bar do Zé, adaptado à adega (interface
preto e dourado, Copão, entregador e mapa preservados):
- Estoque em unidades com entrada por caixa/fardo/engradado (presets
  editáveis), mínimo/meta/fornecedor, lista de compra do fornecedor,
  reserva enquanto aguarda pagamento, baixa uma vez só na venda paga
  (inclui composição/adicionais do Copão quando há insumo cadastrado)
  e devolução ao cancelar antes de entregar. Zerado = esgotado.
- Pagamento separado: bloco verde Pix direto na conta do dono (BR Code
  com QR e copia e cola, confirmação anti-calote com código do pedido)
  e bloco azul Mercado Pago (cartão Checkout Pro com a taxa incluída
  no valor do cliente — gross-up — para o dono receber cheio).
  Pix/cartão/dinheiro no caixa/retirada/entrega continuam.
- Caixa/estoque protegidos por senha do dono (hash PBKDF2, sessão,
  primeiro acesso cria a senha). Cardápio aberto; entregador com código.
- Nota fiscal de entrada no estoque: upload de XML da NF-e ou PDF do
  DANFE, tela de conferência editável (nada entra sem confirmar),
  casamento com produto existente ou criação de novo, soma no estoque,
  custo atualizado, compra registrada com o arquivo guardado no banco
  (mesmo padrão base64 da foto de produto, sem credencial nova) e,
  depois, pedido de foto dos produtos que ficaram sem imagem (dá pra
  pular e fazer depois na aba Produtos). Mesma nota/chave não entra
  duas vezes sem aviso e confirmação explícita do dono.
- Imprimir vendas do dia/período (A4 e PDF), além da notinha térmica.
- Notificações push (Web Push) pro dono: botão discreto no topo do
  caixa ativa neste aparelho (permissão só ao clicar); pedido novo e
  pagamento aprovado pelo webhook do Mercado Pago avisam mesmo com o
  caixa fechado. Chaves VAPID só por variável de ambiente
  (VAPID_PUBLIC_KEY/VAPID_PRIVATE_KEY/VAPID_SUBJECT); sem chave, o
  botão avisa que falta configurar e nada quebra. Exige HTTPS
  (no iPhone, só com o caixa instalado na tela de início como PWA).

- Com MONGO_URI válido no .env: usa MongoDB (produtos, pedidos,
  entregadores, config, contadores, compras_estoque).
- Sem MONGO_URI (ou Mongo inacessível na subida): sobe em MODO
  DEMONSTRAÇÃO em memória, para testar sem banco — MAS o registro do
  dono (hash da senha/sessões) e o cadastro da empresa persistem em
  arquivo local (registro_dono.json, ou ADEGA_REGISTRO_LOCAL), pra
  recarregar/reiniciar nunca voltar ao primeiro acesso depois de
  criado. Se o Mongo voltar, o servidor reconecta sozinho e migra
  esse registro pro banco sem sobrescrever o que já estiver lá.
  Os demais dados da demonstração continuam só em memória.
"""
import base64
import difflib
import hashlib
import importlib.util
import hmac
import io
import json
import math
import os
import re
import secrets
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zlib
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import (Flask, Response, jsonify, make_response, redirect,
                   render_template, request, send_from_directory)

load_dotenv()

app = Flask(__name__)
# Foto continua validada em 1,5 MB em _ler_foto_enviada; o teto maior
# é para o arquivo da nota de entrada (XML/PDF do DANFE, máx. 8 MB).
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

MONGO_URI = os.environ.get("MONGO_URI", "").strip()
MONGO_DB = os.environ.get("MONGO_DB", "adega").strip() or "adega"

STATUS_VALIDOS = ["novo", "preparando", "pronto", "entregue", "finalizado", "cancelado"]
TIPOS_VALIDOS = ["balcao", "retirada", "entrega"]
PAGAMENTOS_VALIDOS = ["pix", "pix_direto", "cartao", "dinheiro", "mercadopago"]
ENTREGA_STATUS = ["aguardando", "aceito", "saiu_para_entrega", "entregue", "cancelado"]


def parse_valor(valor):
    """Aceita 25, 25.5, "25,50" e "R$ 1.234,56" -> float."""
    if valor is None or valor == "":
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = str(valor).strip().replace("R$", "").replace(" ", "")
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    return float(texto)


def parse_bool(valor, padrao=True):
    if valor is None:
        return padrao
    if isinstance(valor, bool):
        return valor
    return str(valor).strip().lower() in ("1", "true", "sim", "on", "ativo")


def agora_iso():
    return datetime.now(timezone.utc).isoformat()


def dinheiro(valor):
    return round(float(valor or 0) + 1e-9, 2)


def _sem_acento_norm(texto):
    texto = unicodedata.normalize("NFKD", str(texto or "").strip().lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", texto)


# NCM automático (tabela conferida na fonte indicada pelo dono:
# beevix.com.br/ncm/produto/bebidas). Só bebida confirmada recebe
# automático; gin, licor, energético, copão/drink misto, gelo,
# cigarro/tabacaria, petisco e suco de fruta ficam manuais (campo
# editável, sem inventar código). Não altera produto já cadastrado:
# preenche no cadastro novo e na próxima edição (formulário).
def _ncm_automatico(nome, categoria=""):
    n = _sem_acento_norm(nome)
    c = _sem_acento_norm(categoria)
    # Sem automático confirmado: nunca chutar (copão de vodka não é vodka).
    if (c in ("copao", "energeticos", "gelo", "cigarros e tabacaria",
              "petiscos e conveniencia")
            or any(t in n for t in ("copao", "energetico", "licor",
                                    "gelo", "cigarro", "tabacaria",
                                    "suco", "champanha", "champagne"))
            or re.search(r"\bgin\b", n)):
        return ""
    if "cerveja" in n and ("sem alcool" in n or "zero alcool" in n
                           or "0,0" in n or "0.0" in n):
        return "2202.91.00"  # cerveja sem álcool
    if "cerveja" in n or c in ("cerveja", "cervejas"):
        return "2203.00.00"  # cerveja de malte
    if "espumante" in n:
        return "2204.10.90"  # espumante (não champanha)
    if "vinho" in n or c in ("vinho", "vinhos"):
        return "2204.21.00"  # vinho em recipiente até 2 L
    if "cachaca" in n or re.search(r"\brum\b", n):
        return "2208.40.00"  # cachaça/rum
    if "vodka" in n or "vodca" in n:
        return "2208.60.00"  # vodca/vodka
    if "whisky" in n or "whiskey" in n or "uisque" in n:
        return "2208.30.20"  # uísque/whisky até 2 L
    if ("refrigerante" in n or re.search(r"\brefri\b", n)
            or "tonica" in n or "saborizada" in n
            or c == "refrigerantes"):
        return "2202.10.00"  # refrigerante/água tônica/saborizada
    if "agua" in n or c in ("agua", "aguas"):
        return "2201.10.00"  # água mineral/gaseificada s/ açúcar/aroma
    if "nao alcoolica" in n or "sem alcool" in n:
        return "2202.99.00"  # outras bebidas não alcoólicas
    return ""


def _validar_ncm(valor):
    """Vazio ok. Aceita 8 dígitos com ou sem pontos -> 0000.00.00.
    Levanta ValueError se o formato estiver errado."""
    texto = str(valor or "").strip()
    if not texto:
        return ""
    digitos = re.sub(r"\D", "", texto)
    if len(digitos) != 8 or not re.fullmatch(r"\d{4}(\.\d{2}){2}|\d{8}", texto):
        raise ValueError("NCM inválido: use 8 dígitos, ex.: 2203.00.00 "
                         "(ou deixe vazio).")
    return f"{digitos[:4]}.{digitos[4:6]}.{digitos[6:]}"


# Presets de embalagem de adega (editáveis por produto no estoque).
# A quantidade por caixa VARIA por marca/embalagem: confira na caixa
# que o fornecedor entrega e ajuste no produto se for diferente.
PRESETS_EMBALAGEM = [
    {"chave": "lata", "rotulo": "Lata — caixa com 12", "unidades_por_caixa": 12},
    {"chave": "long_neck", "rotulo": "Long neck — caixa com 24", "unidades_por_caixa": 24},
    {"chave": "garrafa_600", "rotulo": "Garrafa 600 ml — engradado com 24", "unidades_por_caixa": 24},
    {"chave": "litrao", "rotulo": "Litrão — caixa com 12", "unidades_por_caixa": 12},
    {"chave": "refri_2l", "rotulo": "Refrigerante 2 L — fardo com 6", "unidades_por_caixa": 6},
    {"chave": "refri_lata", "rotulo": "Lata de refrigerante/energético — caixa com 12", "unidades_por_caixa": 12},
    {"chave": "destilado", "rotulo": "Destilado — caixa com 12 garrafas", "unidades_por_caixa": 12},
    {"chave": "vinho", "rotulo": "Vinho/espumante — caixa com 6 garrafas", "unidades_por_caixa": 6},
    {"chave": "cigarro", "rotulo": "Cigarro — pacote com 10 maços", "unidades_por_caixa": 10},
    {"chave": "unidade", "rotulo": "Unidade avulsa (sem caixa)", "unidades_por_caixa": 1},
]

# Adicionais do Copão com preço do servidor (o cardápio mostra os mesmos).
EXTRAS_COPAO_SERVIDOR = {
    "gelo de coco": 3.00,
    "gelo de maracuja": 3.00,
    "dose extra": 8.00,
}


# --------------------------------------------------------------------------
# Camada de dados: MongoDB de verdade ou memória (demonstração)
# --------------------------------------------------------------------------
# Registro do dono/empresa NUNCA só em memória: sem MongoDB ele fica em
# arquivo local durável (hash da senha + cadastro da empresa; nunca a
# senha em texto puro, nunca token Pix/Mercado Pago). Era isso que fazia
# a tela voltar ao "primeiro acesso" a cada reinício sem banco.
# ADEGA_REGISTRO_LOCAL aponta pra outro caminho (ex.: disco persistente
# da hospedagem). Não compartilhe nem coloque esse arquivo no zip.
ARQUIVO_REGISTRO_LOCAL = os.environ.get(
    "ADEGA_REGISTRO_LOCAL", "").strip() or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "registro_dono.json")
# Só estas chaves de config persistem no arquivo local.
_CHAVES_REGISTRO_LOCAL = {"auth_dono": "_auth",
                          "cadastro_loja": "_config_cadastro_loja"}


class Store:
    def __init__(self):
        self.modo = "demonstracao"
        self.db = None
        self.erro_mongo = None
        self.erro_registro_local = None
        self._registro_lock = threading.Lock()
        self._ultima_tentativa_mongo = 0.0
        self._produtos = []   # memória
        self._pedidos = []    # memória
        self._entregadores = []  # memória
        self._config_mp = None   # memória (config do Mercado Pago)
        self._config_loja = None  # memória (abertura/fechamento da loja)
        self._config_pix = None   # memória (Pix direto do dono)
        self._config_cadastro_loja = None  # cadastro/CNPJ da loja
        self._auth = None         # senha (hash)/sessões do dono
        self._compras_estoque = {}  # memória (idempotência lista de compra)
        self._notas_entrada = []  # memória (notas fiscais de entrada)
        self._push_subscriptions = []  # memória (assinaturas push do dono)
        self._contador_pedido = 0
        self._carregar_registro_local()
        if MONGO_URI:
            self._conectar_mongo()

    # ---- registro local do dono/empresa (reserva sem MongoDB) ----
    def _carregar_registro_local(self):
        try:
            with open(ARQUIVO_REGISTRO_LOCAL, encoding="utf-8") as arq:
                dados = json.load(arq)
        except FileNotFoundError:
            return  # vazio de verdade: primeiro acesso
        except Exception as exc:
            # Arquivo ilegível/corrompido: não apaga — guarda ao lado
            # com data e começa vazio, avisando no status/log.
            self.erro_registro_local = str(exc)
            try:
                os.replace(
                    ARQUIVO_REGISTRO_LOCAL,
                    ARQUIVO_REGISTRO_LOCAL + ".corrompido-"
                    + datetime.now().strftime("%Y%m%d%H%M%S"))
            except Exception:
                pass
            return
        if isinstance(dados, dict):
            for chave, memoria in _CHAVES_REGISTRO_LOCAL.items():
                if isinstance(dados.get(chave), dict) and dados[chave]:
                    setattr(self, memoria, dados[chave])

    def _gravar_registro_local(self, chave, config):
        """Grava auth_dono/cadastro_loja no arquivo local (atômico).
        Levanta OSError se não conseguir — quem chamou NÃO pode dizer
        que salvou. A memória só muda depois da gravação dar certo."""
        with self._registro_lock:
            dados = {}
            for outra, memoria in _CHAVES_REGISTRO_LOCAL.items():
                valor = config if outra == chave else getattr(self, memoria)
                if valor:
                    dados[outra] = valor
            pasta = os.path.dirname(
                os.path.abspath(ARQUIVO_REGISTRO_LOCAL))
            os.makedirs(pasta, exist_ok=True)
            temporario = ARQUIVO_REGISTRO_LOCAL + ".tmp"
            with open(temporario, "w", encoding="utf-8") as arq:
                json.dump(dados, arq, ensure_ascii=False)
                arq.flush()
                os.fsync(arq.fileno())
            try:
                os.chmod(temporario, 0o600)
            except Exception:
                pass
            os.replace(temporario, ARQUIVO_REGISTRO_LOCAL)
            self.erro_registro_local = None

    def _conectar_mongo(self):
        """True se conectou. Ao conectar, migra o registro local pro
        banco SÓ onde o banco ainda está vazio (nunca sobrescreve)."""
        self._ultima_tentativa_mongo = time.time()
        try:
            from pymongo import MongoClient
            from bson import ObjectId  # noqa: F401

            client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=2500)
            client.admin.command("ping")
            db = client[MONGO_DB]
            try:
                db.compras_estoque.create_index("chave", unique=True)
                # identidade da nota NÃO é única: duplicada só entra
                # com confirmação explícita do dono (fica registrada).
                db.notas_entrada.create_index("identidade")
                db.push_subscriptions.create_index(
                    "endpoint", unique=True)
            except Exception:
                pass
            for chave, memoria in _CHAVES_REGISTRO_LOCAL.items():
                local = getattr(self, memoria)
                if local and not db.config.find_one({"_id": chave}):
                    db.config.update_one({"_id": chave},
                                         {"$set": dict(local)},
                                         upsert=True)
            self.db = db
            self.modo = "mongodb"
            self.erro_mongo = None
            return True
        except Exception as exc:  # banco fora do ar etc.: não derruba o app
            self.erro_mongo = str(exc)
            self.db = None
            self.modo = "demonstracao"
            return False

    def _garantir_mongo(self):
        """Mongo configurado mas fora do ar na subida não condena o
        processo à memória pra sempre: tenta de novo (no máx. 1x a
        cada 30s) quando o registro do dono/empresa é acessado."""
        if self.db is not None or not MONGO_URI:
            return
        if time.time() - self._ultima_tentativa_mongo < 30:
            return
        with self._registro_lock:
            if self.db is None and \
                    time.time() - self._ultima_tentativa_mongo >= 30:
                self._conectar_mongo()

    # ---- produtos ----
    def listar_produtos(self):
        if self.db is not None:
            return [self._doc(p) for p in self.db.produtos.find().sort([("categoria", 1), ("nome", 1)])]
        return sorted((dict(p) for p in self._produtos), key=lambda p: (p["categoria"], p["nome"]))

    def obter_produto(self, produto_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                doc = self.db.produtos.find_one({"_id": ObjectId(produto_id)})
            except InvalidId:
                doc = self.db.produtos.find_one({"_id": produto_id})
            return self._doc(doc) if doc else None
        return next((dict(p) for p in self._produtos if p["id"] == produto_id), None)

    def produto_por_nome(self, nome):
        nome_norm = (nome or "").strip().lower()
        for p in self.listar_produtos():
            if p["nome"].strip().lower() == nome_norm:
                return p
        return None

    def criar_produto(self, dados):
        agora = datetime.now(timezone.utc).isoformat()
        produto = {
            "nome": dados["nome"].strip(),
            # código do fornecedor / EAN (código de barras): casam o item
            # da nota de entrada com o produto já cadastrado
            "codigo": str(dados.get("codigo") or "").strip()[:40],
            "ean": re.sub(r"\D", "", str(dados.get("ean") or ""))[:14],
            "categoria": (dados.get("categoria") or "Geral").strip(),
            "descricao": (dados.get("descricao") or "").strip(),
            # NCM: manual manda; vazio em bebida conhecida preenche
            "ncm": (_validar_ncm(dados.get("ncm"))
                    or _ncm_automatico(dados.get("nome"),
                                       dados.get("categoria"))),
            "preco": round(parse_valor(dados.get("preco")), 2),
            "custo": round(parse_valor(dados.get("custo")), 2),
            "quantidade": int(dados.get("quantidade") or 0),
            "estoque_minimo": int(dados.get("estoque_minimo") or 0),
            # 0 = meta automática (mínimo + 1 caixa) na lista de compra
            "estoque_meta": int(dados.get("estoque_meta") or 0),
            "fornecedor": str(dados.get("fornecedor") or "").strip()[:80],
            "fornecedor_whatsapp": re.sub(
                r"\D", "", str(dados.get("fornecedor_whatsapp") or ""))[:13],
            "unidades_por_caixa": max(
                1, int(dados.get("unidades_por_caixa") or 1)),
            "embalagem": str(dados.get("embalagem")
                             or "Unidade avulsa (sem caixa)"),
            # composição: insumos baixados junto (ex.: Copão -> energético)
            "composicao": dados.get("composicao") or [],
            "controla_estoque": parse_bool(dados.get("controla_estoque"), True),
            "ativo": parse_bool(dados.get("ativo"), True),
            # +18: bebida alcoólica / cigarro / tabacaria
            "maioridade": parse_bool(dados.get("maioridade"), False),
            "imagem_base64": dados.get("imagem_base64"),
            "imagem_tipo": dados.get("imagem_tipo"),
            "criado_em": agora,
            "atualizado_em": agora,
        }
        if self.db is not None:
            res = self.db.produtos.insert_one(produto)
            produto["id"] = str(res.inserted_id)
        else:
            produto["id"] = uuid.uuid4().hex[:12]
            self._produtos.append(produto)
        return produto

    def atualizar_produto(self, produto_id, campos):
        permitidos = {"nome", "codigo", "ean", "categoria", "descricao", "ncm",
                      "preco", "custo",
                      "quantidade", "estoque_minimo", "estoque_meta",
                      "fornecedor", "fornecedor_whatsapp",
                      "unidades_por_caixa", "embalagem", "composicao",
                      "controla_estoque",
                      "ativo", "maioridade", "imagem_base64", "imagem_tipo"}
        campos = {k: v for k, v in campos.items() if k in permitidos}
        if "ncm" in campos:
            campos["ncm"] = _validar_ncm(campos["ncm"])
            if not campos["ncm"]:
                atual = self.obter_produto(produto_id) or {}
                campos["ncm"] = _ncm_automatico(
                    campos.get("nome", atual.get("nome")),
                    campos.get("categoria", atual.get("categoria")))
        for k in ("preco", "custo"):
            if k in campos:
                campos[k] = round(parse_valor(campos[k]), 2)
        for k in ("controla_estoque", "ativo", "maioridade"):
            if k in campos:
                campos[k] = parse_bool(campos[k], True)
        campos["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        for k in ("quantidade", "estoque_minimo", "estoque_meta"):
            if k in campos:
                campos[k] = int(campos[k])
        if "unidades_por_caixa" in campos:
            campos["unidades_por_caixa"] = max(
                1, int(campos["unidades_por_caixa"]))
        if "fornecedor" in campos:
            campos["fornecedor"] = str(campos["fornecedor"] or "").strip()[:80]
        if "fornecedor_whatsapp" in campos:
            campos["fornecedor_whatsapp"] = re.sub(
                r"\D", "", str(campos["fornecedor_whatsapp"] or ""))[:13]
        if "codigo" in campos:
            campos["codigo"] = str(campos["codigo"] or "").strip()[:40]
        if "ean" in campos:
            campos["ean"] = re.sub(r"\D", "", str(campos["ean"] or ""))[:14]
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                oid = ObjectId(produto_id)
            except InvalidId:
                oid = produto_id
            self.db.produtos.update_one({"_id": oid}, {"$set": campos})
        else:
            for p in self._produtos:
                if p["id"] == produto_id:
                    p.update(campos)
        return self.obter_produto(produto_id)

    def excluir_produto(self, produto_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                oid = ObjectId(produto_id)
            except InvalidId:
                oid = produto_id
            return self.db.produtos.delete_one({"_id": oid}).deleted_count > 0
        antes = len(self._produtos)
        self._produtos = [p for p in self._produtos if p["id"] != produto_id]
        return len(self._produtos) < antes

    def ajustar_estoque(self, produto_id, nova_quantidade):
        return self.atualizar_produto(produto_id, {"quantidade": int(nova_quantidade)})

    # ---- pedidos ----
    def proximo_numero_pedido(self):
        if self.db is not None:
            doc = self.db.contadores.find_one_and_update(
                {"_id": "pedido"}, {"$inc": {"seq": 1}},
                upsert=True, return_document=True,
            )
            return int(doc["seq"])
        self._contador_pedido += 1
        return self._contador_pedido

    def criar_pedido(self, pedido):
        pedido["numero"] = self.proximo_numero_pedido()
        pedido["criado_em"] = datetime.now(timezone.utc).isoformat()
        pedido["atualizado_em"] = pedido["criado_em"]
        if self.db is not None:
            res = self.db.pedidos.insert_one(dict(pedido))
            pedido["id"] = str(res.inserted_id)
        else:
            pedido["id"] = uuid.uuid4().hex[:12]
            self._pedidos.append(pedido)
        return pedido

    def listar_pedidos(self, status=None):
        if self.db is not None:
            filtro = {"status": status} if status else {}
            docs = self.db.pedidos.find(filtro).sort("numero", -1)
            return [self._doc(d) for d in docs]
        pedidos = [dict(p) for p in self._pedidos]
        if status:
            pedidos = [p for p in pedidos if p["status"] == status]
        return sorted(pedidos, key=lambda p: p["numero"], reverse=True)

    def obter_pedido(self, pedido_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                doc = self.db.pedidos.find_one({"_id": ObjectId(pedido_id)})
            except InvalidId:
                doc = None
            return self._doc(doc) if doc else None
        return next((dict(p) for p in self._pedidos if p["id"] == pedido_id), None)

    def obter_pedido_por_numero(self, numero):
        try:
            numero = int(numero)
        except (TypeError, ValueError):
            return None
        if self.db is not None:
            doc = self.db.pedidos.find_one({"numero": numero})
            return self._doc(doc) if doc else None
        return next((dict(p) for p in self._pedidos if p.get("numero") == numero), None)

    def atualizar_pedido(self, pedido_id, campos):
        campos = dict(campos)
        campos["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                oid = ObjectId(pedido_id)
            except InvalidId:
                return None
            self.db.pedidos.update_one({"_id": oid}, {"$set": campos})
        else:
            for ped in self._pedidos:
                if ped["id"] == pedido_id:
                    ped.update(campos)
        return self.obter_pedido(pedido_id)

    def atualizar_status_pedido(self, pedido_id, status):
        if self.db is not None:
            from bson import ObjectId

            self.db.pedidos.update_one(
                {"_id": ObjectId(pedido_id)},
                {"$set": {"status": status,
                          "atualizado_em": datetime.now(timezone.utc).isoformat()}},
            )
        else:
            for p in self._pedidos:
                if p["id"] == pedido_id:
                    p["status"] = status
                    p["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        return self.obter_pedido(pedido_id)

    # ---- entregadores (cadastro + foto) ----
    # A foto fica guardada no banco como base64 pequeno (o navegador já
    # redimensiona para ~512px antes de enviar) e é servida em
    # /api/entregadores/<id>/foto. Assim não depende de pasta de uploads
    # nem some num deploy novo, e o zip vai sem foto de ninguém.
    def listar_entregadores(self):
        if self.db is not None:
            return [self._doc(e) for e in self.db.entregadores.find().sort("nome", 1)]
        return sorted((dict(e) for e in self._entregadores), key=lambda e: e["nome"])

    def obter_entregador(self, entregador_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                doc = self.db.entregadores.find_one({"_id": ObjectId(entregador_id)})
            except InvalidId:
                doc = None
            return self._doc(doc) if doc else None
        return next((dict(e) for e in self._entregadores
                     if e["id"] == entregador_id), None)

    def criar_entregador(self, dados):
        agora = datetime.now(timezone.utc).isoformat()
        entregador = {
            "nome": dados["nome"].strip(),
            "telefone": (dados.get("telefone") or "").strip(),
            "veiculo": (dados.get("veiculo") or "").strip(),
            "placa": (dados.get("placa") or "").strip().upper(),
            "foto_base64": dados.get("foto_base64"),
            "foto_tipo": dados.get("foto_tipo"),
            "ativo": True,
            "criado_em": agora,
            "atualizado_em": agora,
        }
        if self.db is not None:
            res = self.db.entregadores.insert_one(dict(entregador))
            entregador["id"] = str(res.inserted_id)
        else:
            entregador["id"] = uuid.uuid4().hex[:12]
            self._entregadores.append(entregador)
        return entregador

    def atualizar_entregador(self, entregador_id, campos):
        permitidos = {"nome", "telefone", "veiculo", "placa",
                      "foto_base64", "foto_tipo", "ativo"}
        campos = {k: v for k, v in campos.items() if k in permitidos}
        if "placa" in campos and campos["placa"]:
            campos["placa"] = str(campos["placa"]).strip().upper()
        campos["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                oid = ObjectId(entregador_id)
            except InvalidId:
                return None
            self.db.entregadores.update_one({"_id": oid}, {"$set": campos})
        else:
            for e in self._entregadores:
                if e["id"] == entregador_id:
                    e.update(campos)
        return self.obter_entregador(entregador_id)

    # ---- configuração do Mercado Pago (coleção config) ----
    # O Access Token fica SÓ no servidor: nunca volta para o navegador
    # (a tela do caixa recebe só a versão mascarada) e nunca vai para
    # o cardápio/cliente, log ou zip. É credencial sensível: a tela do
    # caixa é protegida pela senha do dono (login).
    def obter_config_mp(self):
        if self.db is not None:
            doc = self.db.config.find_one({"_id": "mercadopago"})
            if doc:
                doc = dict(doc); doc.pop("_id", None); return doc
            return None
        return dict(self._config_mp) if self._config_mp else None

    def salvar_config_mp(self, config):
        config = dict(config)
        config["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            self.db.config.update_one({"_id": "mercadopago"},
                                      {"$set": config}, upsert=True)
        else:
            self._config_mp = config
        return self.obter_config_mp()

    # ---- abertura/fechamento da loja (coleção config) ----
    def obter_config_loja(self):
        if self.db is not None:
            doc = self.db.config.find_one({"_id": "loja"})
            if doc:
                doc = dict(doc); doc.pop("_id", None); return doc
            return None
        return dict(self._config_loja) if self._config_loja else None

    def salvar_config_loja(self, config):
        config = dict(config)
        config["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            self.db.config.update_one({"_id": "loja"},
                                      {"$set": config}, upsert=True)
        else:
            self._config_loja = config
        return self.obter_config_loja()

    # ---- Pix direto / senha do dono / lista de compra ----
    def _obter_config_doc(self, chave, memoria):
        self._garantir_mongo()
        if self.db is not None:
            doc = self.db.config.find_one({"_id": chave})
            if doc:
                doc = dict(doc); doc.pop("_id", None); return doc
            return None
        valor = getattr(self, memoria)
        return dict(valor) if valor else None

    def _salvar_config_doc(self, chave, memoria, config):
        config = dict(config)
        config["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        self._garantir_mongo()
        if self.db is not None:
            self.db.config.update_one({"_id": chave},
                                      {"$set": config}, upsert=True)
            if chave in _CHAVES_REGISTRO_LOCAL:
                setattr(self, memoria, config)  # espelho p/ migração
        elif chave in _CHAVES_REGISTRO_LOCAL:
            # Dono/empresa sem Mongo: arquivo local primeiro; se a
            # gravação falhar, levanta e a memória fica como estava.
            self._gravar_registro_local(chave, config)
            setattr(self, memoria, config)
        else:
            setattr(self, memoria, config)
        return self._obter_config_doc(chave, memoria)

    def obter_config_pix(self):
        return self._obter_config_doc("pix_direto", "_config_pix")

    def salvar_config_pix(self, config):
        return self._salvar_config_doc("pix_direto", "_config_pix", config)

    def obter_config_cadastro_loja(self):
        return self._obter_config_doc("cadastro_loja",
                                      "_config_cadastro_loja")

    def salvar_config_cadastro_loja(self, config):
        return self._salvar_config_doc("cadastro_loja",
                                       "_config_cadastro_loja", config)

    def obter_auth(self):
        return self._obter_config_doc("auth_dono", "_auth") or {}

    def salvar_auth(self, auth):
        return self._salvar_config_doc("auth_dono", "_auth", auth)

    def registrar_compra_estoque(self, chave, registro):
        """True se registrou agora; False se essa chave já tinha entrado
        (apertar 'chegou a compra' duas vezes não soma de novo)."""
        if self.db is not None:
            try:
                self.db.compras_estoque.insert_one(
                    {"chave": chave, **registro})
                return True
            except Exception as exc:
                if exc.__class__.__name__ == "DuplicateKeyError":
                    return False
                raise
        if chave in self._compras_estoque:
            return False
        self._compras_estoque[chave] = registro
        return True

    # ---- notas fiscais de entrada (compra registrada + arquivo) ----
    # O arquivo (XML/PDF) fica em base64 no banco, igual à foto do
    # produto: não depende de pasta de uploads nem de credencial nova.
    def buscar_nota_entrada(self, identidade):
        if not identidade:
            return None
        if self.db is not None:
            doc = self.db.notas_entrada.find_one(
                {"identidade": identidade}, sort=[("criado_em", 1)])
            return self._doc(doc) if doc else None
        return next((dict(n) for n in self._notas_entrada
                     if n.get("identidade") == identidade), None)

    def listar_notas_entrada(self, limite=20):
        if self.db is not None:
            docs = self.db.notas_entrada.find().sort(
                "criado_em", -1).limit(int(limite))
            return [self._doc(d) for d in docs]
        return [dict(n) for n in
                sorted(self._notas_entrada,
                       key=lambda n: n.get("criado_em") or "",
                       reverse=True)[:int(limite)]]

    def obter_nota_entrada(self, nota_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                doc = self.db.notas_entrada.find_one(
                    {"_id": ObjectId(nota_id)})
            except InvalidId:
                doc = None
            return self._doc(doc) if doc else None
        return next((dict(n) for n in self._notas_entrada
                     if n["id"] == nota_id), None)

    def registrar_nota_entrada(self, registro):
        registro = dict(registro)
        registro["criado_em"] = agora_iso()
        if self.db is not None:
            res = self.db.notas_entrada.insert_one(dict(registro))
            registro["id"] = str(res.inserted_id)
        else:
            registro["id"] = uuid.uuid4().hex[:12]
            self._notas_entrada.append(registro)
        return registro

    # ---- notificações push do dono (Web Push) ----
    # Uma assinatura por aparelho do dono (endpoint é único). Guardada
    # ligada ao dono/loja; assinatura expirada (404/410 no envio) é
    # removida na hora pelo enviador.
    def salvar_push_subscription(self, registro):
        registro = dict(registro)
        registro["atualizado_em"] = agora_iso()
        if self.db is not None:
            self.db.push_subscriptions.update_one(
                {"endpoint": registro["endpoint"]},
                {"$set": registro,
                 "$setOnInsert": {"criado_em": registro["atualizado_em"]}},
                upsert=True)
            doc = self.db.push_subscriptions.find_one(
                {"endpoint": registro["endpoint"]})
            return self._doc(doc) if doc else registro
        for existente in self._push_subscriptions:
            if existente.get("endpoint") == registro["endpoint"]:
                registro.setdefault("criado_em",
                                    existente.get("criado_em"))
                existente.update(registro)
                return dict(existente)
        registro.setdefault("criado_em", registro["atualizado_em"])
        registro["id"] = uuid.uuid4().hex[:12]
        self._push_subscriptions.append(registro)
        return dict(registro)

    def listar_push_subscriptions(self):
        if self.db is not None:
            return [self._doc(d) for d in
                    self.db.push_subscriptions.find()]
        return [dict(d) for d in self._push_subscriptions]

    def remover_push_subscription(self, endpoint):
        if self.db is not None:
            res = self.db.push_subscriptions.delete_one(
                {"endpoint": endpoint})
            return bool(res.deleted_count)
        antes = len(self._push_subscriptions)
        self._push_subscriptions = [
            d for d in self._push_subscriptions
            if d.get("endpoint") != endpoint]
        return len(self._push_subscriptions) < antes

    @staticmethod
    def _doc(doc):
        if doc is None:
            return None
        doc = dict(doc)
        doc["id"] = str(doc.pop("_id"))
        return doc


store = Store()


def erro(mensagem, codigo=400):
    return jsonify({"ok": False, "erro": mensagem}), codigo

# --------------------------------------------------------------------------
# Login do dono/caixa: senha com hash seguro + sessão no aparelho (cookie)
# --------------------------------------------------------------------------
# Mesmo padrão do Bar do Zé. A senha NUNCA fica em texto puro: guarda só
# o hash PBKDF2 com sal. A sessão é um código aleatório no cookie; no
# banco fica só o hash desse código, com validade de 30 dias.
# Primeiro acesso em /caixa cria a senha — crie LOGO depois de instalar,
# antes de divulgar o endereço. Esqueci a senha: defina a variável de
# ambiente DONO_SENHA_REDEFINIR com uma senha nova e reinicie o serviço;
# ela vira a senha do dono e derruba as sessões. Depois de entrar, troque
# a senha na aba Ajustes do caixa e APAGUE a variável.
SENHA_DONO_MIN = 6
SESSAO_DONO_DIAS = 30
COOKIE_DONO = "adega_dono"
_tentativas_login = {}  # ip -> [epoch das falhas recentes]
_login_lock = threading.Lock()


def _hash_senha(senha):
    sal = secrets.token_bytes(16)
    iteracoes = 200_000
    derivado = hashlib.pbkdf2_hmac("sha256", senha.encode(), sal, iteracoes)
    return "pbkdf2${}${}${}".format(
        iteracoes, base64.b64encode(sal).decode(),
        base64.b64encode(derivado).decode())


def _conferir_senha(senha, guardado):
    try:
        _, iteracoes, sal_b64, hash_b64 = str(guardado).split("$")
        derivado = hashlib.pbkdf2_hmac(
            "sha256", str(senha).encode(),
            base64.b64decode(sal_b64), int(iteracoes))
        return hmac.compare_digest(base64.b64encode(derivado).decode(),
                                   hash_b64)
    except Exception:
        return False


def tem_senha_dono():
    return bool((store.obter_auth() or {}).get("senha_hash"))


def _hash_token_sessao(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


def _sessoes_vivas(auth):
    limite = time.time()
    return {h: exp for h, exp in (auth.get("sessoes") or {}).items()
            if float(exp or 0) > limite}


def definir_senha_dono(senha, manter_token=None):
    """Grava a senha (só o hash) e derruba as outras sessões abertas."""
    auth = store.obter_auth()
    auth["senha_hash"] = _hash_senha(senha)
    auth["senha_atualizada_em"] = agora_iso()
    sessoes = _sessoes_vivas(auth)
    if manter_token:
        manter = _hash_token_sessao(manter_token)
        sessoes = {h: e for h, e in sessoes.items() if h == manter}
    else:
        sessoes = {}
    auth["sessoes"] = sessoes
    store.salvar_auth(auth)


def criar_sessao_dono():
    token = secrets.token_urlsafe(32)
    auth = store.obter_auth()
    sessoes = _sessoes_vivas(auth)
    sessoes[_hash_token_sessao(token)] = (
        time.time() + SESSAO_DONO_DIAS * 24 * 3600)
    auth["sessoes"] = sessoes
    store.salvar_auth(auth)
    return token


def sessao_dono_valida():
    token = request.cookies.get(COOKIE_DONO) or ""
    if not token or not tem_senha_dono():
        return False
    auth = store.obter_auth()
    return bool(_sessoes_vivas(auth).get(_hash_token_sessao(token)))


def encerrar_sessao_dono():
    token = request.cookies.get(COOKIE_DONO) or ""
    if token:
        auth = store.obter_auth()
        sessoes = _sessoes_vivas(auth)
        sessoes.pop(_hash_token_sessao(token), None)
        auth["sessoes"] = sessoes
        store.salvar_auth(auth)


def _resposta_com_cookie_sessao(resposta, token):
    seguro = bool(request.is_secure or request.headers.get(
        "X-Forwarded-Proto", "").lower() == "https")
    resposta.set_cookie(COOKIE_DONO, token,
                        max_age=SESSAO_DONO_DIAS * 24 * 3600,
                        httponly=True, samesite="Lax", secure=seguro,
                        path="/")
    return resposta


def _validar_nova_senha(senha, confirmar):
    senha = str(senha or "")
    if len(senha) < SENHA_DONO_MIN:
        return (f"A senha precisa ter pelo menos {SENHA_DONO_MIN} "
                "caracteres.")
    if confirmar is not None and senha != str(confirmar or ""):
        return "A confirmação não bate com a senha. Digite de novo."
    return None


def _destino_login(valor):
    """Só volta para telas internas do caixa (nunca para fora)."""
    valor = str(valor or "")
    if valor in ("/caixa", "/estoque", "/produtos", "/ajustes",
                 "/pagamentos", "/caixa/lista-compra", "/caixa/vendas"):
        return valor
    return "/caixa"


# Recuperação de senha esquecida (ver README): variável de ambiente.
_senha_redefinir = os.environ.get("DONO_SENHA_REDEFINIR", "").strip()
if len(_senha_redefinir) >= SENHA_DONO_MIN:
    definir_senha_dono(_senha_redefinir)
    print("Senha do dono redefinida pela variável DONO_SENHA_REDEFINIR. "
          "Entre, troque a senha na aba Ajustes e apague a variável.")


def _rota_protegida(caminho, metodo):
    """APIs do caixa/estoque/admin. Cardápio, pedido do cliente (criar e
    acompanhar o próprio), entregador (código) e webhook ficam abertos,
    como já funcionavam."""
    if caminho in ("/api/dono/sessao", "/api/dono/login",
                   "/api/dono/criar-senha", "/api/dono/logout"):
        return False
    if caminho.startswith("/api/dono/"):
        return True
    if caminho == "/api/status":
        return True
    if caminho == "/api/pedidos" and metodo == "GET":
        return True  # lista completa é do caixa
    if re.match(r"^/api/pedidos/[^/]+/(status|confirmar-pagamento|"
                r"confirmar-pix)$", caminho):
        return True
    if caminho.startswith("/api/impressao/"):
        return True
    if re.match(r"^/api/pedidos/[^/]+/impressao/", caminho):
        return True
    if caminho == "/api/produtos" or caminho.startswith("/api/produtos/"):
        # foto do produto no cardápio continua pública (GET .../imagem)
        if metodo == "GET" and caminho.endswith("/imagem"):
            return False
        return True
    if caminho in ("/api/config/loja",) and metodo != "GET":
        return True
    if caminho.startswith("/api/config/cnpj/") and not tem_senha_dono():
        return False  # primeiro acesso: consultar CNPJ antes de criar a senha
    if caminho.startswith("/api/config/"):
        return True  # Pix direto e Mercado Pago: só o dono vê/edita
    if caminho.startswith("/api/lista-compra") or caminho == "/api/vendas":
        return True
    if caminho.startswith("/api/nota-entrada"):
        return True  # nota de entrada: só o dono logado
    if caminho.startswith("/api/push/"):
        return True  # notificações push: só o dono logado
    return False


@app.before_request
def proteger_caixa():
    caminho = request.path
    if _rota_protegida(caminho, request.method):
        if not sessao_dono_valida():
            return jsonify({"ok": False, "login_necessario": True,
                            "erro": "Faça login no caixa."}), 401
        return None
    if caminho in ("/caixa/lista-compra", "/caixa/lista-compra.txt",
                   "/caixa/lista-compra.pdf", "/caixa/vendas",
                   "/caixa/vendas.pdf"):
        if not sessao_dono_valida():
            return redirect("/caixa?next=" + urllib.parse.quote(caminho))
    return None


@app.route("/api/dono/sessao")
def api_dono_sessao():
    return jsonify({"ok": True, "tem_senha": tem_senha_dono(),
                    "logado": sessao_dono_valida()})


@app.route("/api/dono/criar-senha", methods=["POST"])
def api_dono_criar_senha():
    """Primeiro acesso: o dono cria a senha dele e já entra."""
    if tem_senha_dono():
        return erro("A senha do dono já foi criada. Faça login.", 409)
    dados = request.get_json(silent=True) or {}
    problema = _validar_nova_senha(dados.get("senha"),
                                   dados.get("confirmar"))
    if problema:
        return erro(problema)
    # Cadastro da empresa vem junto do primeiro acesso (mesma tela da
    # senha). Valida ANTES de criar a senha: CNPJ/e-mail errado não cria
    # nada. Cadastro todo em branco não apaga um cadastro já salvo.
    cadastro_cfg = None
    cadastro_dados = dados.get("cadastro")
    if isinstance(cadastro_dados, dict) and any(
            str(v or "").strip() for v in cadastro_dados.values()
            if not isinstance(v, (dict, bool))):
        cadastro_cfg, problema = _preparar_cadastro_loja(cadastro_dados)
        if problema:
            return erro(problema + " A senha ainda não foi criada: "
                        "corrija o cadastro ou deixe em branco.")
    try:
        # Empresa antes da senha: se algo falhar no meio, o cadastro
        # continua salvo e volta preenchido no primeiro acesso.
        if cadastro_cfg is not None:
            store.salvar_config_cadastro_loja(cadastro_cfg)
        definir_senha_dono(str(dados["senha"]))
    except Exception:
        if not tem_senha_dono():
            return erro("Não consegui gravar o registro do dono de "
                        "forma permanente (banco/arquivo local "
                        "indisponível). Confira o MONGO_URI ou a "
                        "permissão de escrita do servidor e tente de "
                        "novo — nada foi criado pela metade.", 500)
    # Confere relendo: só diz "salvo" se o registro existe de verdade.
    if not tem_senha_dono():
        return erro("O registro não persistiu. Confira o MONGO_URI ou "
                    "a permissão de escrita do servidor e tente de "
                    "novo.", 500)
    try:
        token = criar_sessao_dono()
    except Exception:
        return jsonify({"ok": True, "mensagem": "Registro criado! "
                        "Entre com a senha do dono. 🍺",
                        "destino": "/caixa"})
    resposta = make_response(jsonify(
        {"ok": True, "mensagem": "Senha criada e cadastro da empresa "
         "salvo! Bem-vindo ao caixa. 🍺" if cadastro_cfg is not None
         else "Senha criada! Bem-vindo ao caixa. 🍺",
         "destino": _destino_login(dados.get("next"))}))
    return _resposta_com_cookie_sessao(resposta, token)


@app.route("/api/dono/login", methods=["POST"])
def api_dono_login():
    if not tem_senha_dono():
        return erro("Ainda não há senha: crie a senha do dono primeiro.",
                    409)
    ip = request.remote_addr or "?"
    agora_epoch = time.time()
    with _login_lock:
        falhas = [t for t in _tentativas_login.get(ip, [])
                  if agora_epoch - t < 600]
        _tentativas_login[ip] = falhas
    if len(falhas) >= 10:
        return erro("Muitas tentativas erradas. Espere 10 minutos e "
                    "tente de novo.", 429)
    dados = request.get_json(silent=True) or {}
    guardado = (store.obter_auth() or {}).get("senha_hash")
    if not _conferir_senha(dados.get("senha") or "", guardado):
        with _login_lock:
            _tentativas_login.setdefault(ip, []).append(agora_epoch)
        return erro("Senha errada. Confira e tente de novo.", 401)
    with _login_lock:
        _tentativas_login.pop(ip, None)
    try:
        token = criar_sessao_dono()
    except Exception:
        return erro("Senha certa, mas não consegui gravar a sessão "
                    "(banco/arquivo local indisponível). Confira o "
                    "MONGO_URI ou a permissão de escrita do servidor.",
                    500)
    resposta = make_response(jsonify(
        {"ok": True, "mensagem": "Login feito! 🍺",
         "destino": _destino_login(dados.get("next"))}))
    return _resposta_com_cookie_sessao(resposta, token)


@app.route("/api/dono/logout", methods=["POST"])
def api_dono_logout():
    encerrar_sessao_dono()
    resposta = make_response(jsonify({"ok": True,
                                      "mensagem": "Você saiu. Até logo!"}))
    resposta.delete_cookie(COOKIE_DONO, path="/")
    return resposta


@app.route("/api/dono/trocar-senha", methods=["POST"])
def api_dono_trocar_senha():
    # Exige sessão (before_request já barrou quem não está logado).
    dados = request.get_json(silent=True) or {}
    guardado = (store.obter_auth() or {}).get("senha_hash")
    if not _conferir_senha(dados.get("senha_atual") or "", guardado):
        return erro("A senha atual não bate. Confira e tente de novo.", 401)
    problema = _validar_nova_senha(dados.get("nova_senha"),
                                   dados.get("confirmar"))
    if problema:
        return erro(problema)
    definir_senha_dono(str(dados["nova_senha"]),
                       manter_token=request.cookies.get(COOKIE_DONO))
    return jsonify({"ok": True,
                    "mensagem": "Senha trocada! As outras sessões abertas "
                                "foram encerradas."})



# --------------------------------------------------------------------------
# Páginas
# --------------------------------------------------------------------------
def _tela_login_dono(destino):
    """Login do dono; no primeiro acesso (sem senha) a mesma tela traz o
    cadastro da empresa, já preenchido se houver um salvo."""
    tem_senha = tem_senha_dono()
    return render_template(
        "login_dono.html", tem_senha=tem_senha, destino=destino,
        sem_mongo=store.db is None,
        cadastro={} if tem_senha else _config_cadastro_loja())


@app.route("/")
def index():
    return redirect("/cardapio")


@app.route("/cardapio")
def cardapio():
    return render_template("cardapio.html")


@app.route("/caixa")
def caixa():
    if not sessao_dono_valida():
        return _tela_login_dono(_destino_login(request.args.get("next")))
    return render_template("caixa.html", aba="pedidos")


@app.route("/entregador")
def entregador():
    return render_template("entregador.html")


@app.route("/estoque")
def estoque():
    if not sessao_dono_valida():
        return _tela_login_dono("/estoque")
    return render_template("caixa.html", aba="estoque")


@app.route("/produtos")
def produtos():
    if not sessao_dono_valida():
        return _tela_login_dono("/produtos")
    return render_template("caixa.html", aba="produtos")


@app.route("/ajustes")
@app.route("/pagamentos")
def ajustes():
    if not sessao_dono_valida():
        return _tela_login_dono("/ajustes")
    return render_template("caixa.html", aba="ajustes")


@app.route("/pedido/<pedido_id>")
def tela_apresentar_pedido(pedido_id):
    """Tela grande AGUARDANDO PIX / PAGO para apresentar no caixa."""
    return render_template("pedido_apresentar.html", pedido_id=pedido_id)


# --------------------------------------------------------------------------
# Notificações push do dono (Web Push / PWA mínimo do caixa)
# --------------------------------------------------------------------------
# O dono ativa no botão discreto do topo do caixa (permissão do
# navegador só ao clicar). A assinatura de cada aparelho fica no banco
# (coleção push_subscriptions), ligada ao dono/loja. Eventos: pedido
# novo e pagamento aprovado pelo webhook do Mercado Pago (confirmação
# que o próprio dono faz no caixa não gera push pra ele mesmo).
# Chaves VAPID SÓ por variável de ambiente — nunca no código/zip:
#   VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY / VAPID_SUBJECT
# Sem chave (ou sem a biblioteca pywebpush), o botão avisa que falta
# configurar e o resto do sistema segue igual. Push exige HTTPS
# (localhost serve pra testar); no iPhone, só com o caixa instalado
# na tela de início (PWA) e permissão aceita naquele aparelho.
@app.route("/sw.js")
def service_worker():
    """Service worker na raiz (escopo /), sem cache de tela: só push."""
    resposta = send_from_directory(app.static_folder, "sw.js",
                                   mimetype="application/javascript")
    resposta.headers["Service-Worker-Allowed"] = "/"
    resposta.headers["Cache-Control"] = "no-cache"
    return resposta


@app.route("/manifest.webmanifest")
def manifest_pwa():
    resposta = send_from_directory(
        app.static_folder, "manifest.webmanifest",
        mimetype="application/manifest+json")
    resposta.headers["Cache-Control"] = "no-cache"
    return resposta


def _vapid_config():
    """Lê as chaves do ambiente na hora (Render/.env). A chave privada
    nunca sai daqui: só a pública vai pra tela do dono ativar."""
    publica = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    privada = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    # PEM colado em variável de ambiente costuma vir com \n literal.
    privada = privada.replace("\\n", "\n")
    subject = os.environ.get("VAPID_SUBJECT", "").strip()
    faltando = [nome for nome, valor in (
        ("VAPID_PUBLIC_KEY", publica),
        ("VAPID_PRIVATE_KEY", privada),
        ("VAPID_SUBJECT", subject)) if not valor]
    problema = None
    if faltando:
        problema = ("Falta configurar no servidor (variáveis de "
                    "ambiente): " + ", ".join(faltando) + ".")
    elif not (subject.startswith("mailto:")
              or subject.startswith("https://")):
        problema = ("VAPID_SUBJECT precisa ser um e-mail no formato "
                    "mailto:voce@exemplo.com (ou uma URL https://).")
    else:
        try:
            bruto = base64.urlsafe_b64decode(
                publica + "=" * (-len(publica) % 4))
            if len(bruto) != 65 or bruto[0] != 0x04:
                raise ValueError
        except Exception:
            problema = ("VAPID_PUBLIC_KEY não parece uma chave pública "
                        "VAPID válida (base64url). Gere o par de novo "
                        "e confira as variáveis de ambiente.")
    if problema is None and importlib.util.find_spec("pywebpush") is None:
        problema = ("Falta a biblioteca pywebpush no servidor "
                    "(pip install -r requirements.txt).")
    return {"public_key": publica, "private_key": privada,
            "subject": subject, "configurado": problema is None,
            "problema": problema}


def _validar_push_subscription(dados):
    """(registro, problema). Aceita o JSON que o navegador entrega em
    PushSubscription.toJSON(): endpoint + keys.p256dh/auth."""
    sub = (dados or {}).get("subscription") or dados or {}
    if not isinstance(sub, dict):
        return None, "Assinatura de notificação inválida."
    endpoint = str(sub.get("endpoint") or "").strip()
    chaves = sub.get("keys") or {}
    p256dh = str(chaves.get("p256dh") or "").strip()
    auth = str(chaves.get("auth") or "").strip()
    partes = urllib.parse.urlparse(endpoint)
    if (partes.scheme != "https" or not partes.netloc
            or len(endpoint) > 2048):
        return None, "Assinatura de notificação inválida (endpoint)."
    if not (20 <= len(p256dh) <= 512 and 8 <= len(auth) <= 512):
        return None, "Assinatura de notificação inválida (chaves)."
    cadastro = _config_cadastro_loja()
    loja = (cadastro.get("nome_fantasia")
            or cadastro.get("razao_social") or "Adega").strip()
    return {"endpoint": endpoint,
            "keys": {"p256dh": p256dh, "auth": auth},
            "expiration_time": sub.get("expirationTime"),
            "dono": "dono", "loja": loja,
            "user_agent": str((dados or {}).get("user_agent")
                              or "")[:300]}, None


@app.route("/api/push/config", methods=["GET"])
def api_push_config():
    cfg = _vapid_config()
    return jsonify({"ok": True, "configurado": cfg["configurado"],
                    "public_key": cfg["public_key"]
                    if cfg["configurado"] else None,
                    "problema": cfg["problema"],
                    "aparelhos": len(store.listar_push_subscriptions())})


@app.route("/api/push/subscribe", methods=["POST"])
def api_push_subscribe():
    cfg = _vapid_config()
    if not cfg["configurado"]:
        return erro(cfg["problema"] + " Sem isso não dá pra ativar "
                    "as notificações.", 409)
    registro, problema = _validar_push_subscription(
        request.get_json(silent=True) or {})
    if problema:
        return erro(problema)
    salvo = store.salvar_push_subscription(registro)
    return jsonify({"ok": True,
                    "mensagem": "Notificações ativadas neste aparelho! 🔔",
                    "aparelhos": len(store.listar_push_subscriptions()),
                    "id": salvo.get("id")})


@app.route("/api/push/unsubscribe", methods=["POST"])
def api_push_unsubscribe():
    dados = request.get_json(silent=True) or {}
    endpoint = str(dados.get("endpoint") or "").strip()
    if not endpoint:
        return erro("Informe a assinatura deste aparelho.")
    removida = store.remover_push_subscription(endpoint)
    return jsonify({"ok": True, "removida": removida,
                    "mensagem": "Notificações desativadas neste aparelho.",
                    "aparelhos": len(store.listar_push_subscriptions())})


def _webpush_send(subscription_info, payload, vapid_private_key,
                  vapid_subject):
    """Envio de verdade (pywebpush). Separado pra teste poder mockar
    só esta chamada, sem rede e sem chave real."""
    from pywebpush import webpush
    return webpush(subscription_info=subscription_info, data=payload,
                   vapid_private_key=vapid_private_key,
                   vapid_claims={"sub": vapid_subject},
                   ttl=3600, timeout=10,
                   headers={"Urgency": "high"})


def _enviar_push(titulo, corpo, url="/caixa", tag=None):
    """Manda pra todos os aparelhos do dono. Nunca levanta exceção:
    push falhar não pode quebrar pedido nem pagamento. Assinatura
    expirada/morta (404/410 do serviço de push) é apagada do banco."""
    cfg = _vapid_config()
    if not cfg["configurado"]:
        return {"ok": False, "enviados": 0, "removidas": 0,
                "erro": cfg["problema"]}
    payload = json.dumps({"title": titulo, "body": corpo, "url": url,
                          "tag": tag or "adega",
                          "icon": "/static/img/capa.jpg"},
                         ensure_ascii=False)
    enviados = removidas = 0
    ultimo_erro = None
    for sub in store.listar_push_subscriptions():
        info = {"endpoint": sub.get("endpoint"),
                "keys": sub.get("keys") or {}}
        try:
            _webpush_send(info, payload, cfg["private_key"],
                          cfg["subject"])
            enviados += 1
        except Exception as exc:  # rede, chave errada, expirada...
            status = getattr(getattr(exc, "response", None),
                             "status_code", None)
            if status in (404, 410):
                if store.remover_push_subscription(info["endpoint"]):
                    removidas += 1
            else:
                ultimo_erro = str(exc)[:300]
    return {"ok": ultimo_erro is None, "enviados": enviados,
            "removidas": removidas, "erro": ultimo_erro}


def _notificar_push_async(titulo, corpo, url="/caixa", tag=None):
    """Dispara em segundo plano: cliente/pagamento não esperam o push."""
    def _rodar():
        try:
            resultado = _enviar_push(titulo, corpo, url=url, tag=tag)
            if resultado.get("erro"):
                print("Push não enviado:", resultado["erro"])
        except Exception as exc:  # nunca derruba o servidor
            print("Push falhou:", exc)
    threading.Thread(target=_rodar, daemon=True).start()


def _push_valor(valor):
    return ("R$ " + f"{float(valor or 0):,.2f}"
            .replace(",", "X").replace(".", ",").replace("X", "."))


def _push_resumo_pedido(pedido):
    """Curto e sem dado pessoal (nada de nome/telefone/endereço na
    tela bloqueada): número, valor e mesa/entrega quando houver."""
    partes = [f"Pedido #{pedido.get('numero')}",
              _push_valor(pedido.get("total"))]
    mesa = str(pedido.get("mesa") or "").strip()
    if mesa:
        partes.append(f"Mesa {mesa}")
    elif pedido.get("tipo") == "entrega":
        partes.append("Entrega")
    elif pedido.get("tipo") == "retirada":
        partes.append("Retirada")
    else:
        partes.append("Balcão")
    return " · ".join(partes)


def _notificar_pedido_novo(pedido):
    _notificar_push_async(
        "🍺 Pedido novo na Adega", _push_resumo_pedido(pedido),
        url="/caixa", tag=f"pedido-{pedido.get('id')}-novo")


def _notificar_pagamento_aprovado(pedido):
    _notificar_push_async(
        "💰 Pagamento aprovado",
        _push_resumo_pedido(pedido) + " · Mercado Pago",
        url="/caixa", tag=f"pedido-{pedido.get('id')}-pago")


# --------------------------------------------------------------------------
# API — status
# --------------------------------------------------------------------------
@app.route("/api/status")
def api_status():
    return jsonify({
        "ok": True,
        "modo": store.modo,
        "demonstracao": store.modo == "demonstracao",
        "aviso": ("MODO DEMONSTRAÇÃO: sem MongoDB configurado/acessível, "
                  "produtos/pedidos ficam em memória e somem ao "
                  "reiniciar; o registro do dono e o cadastro da "
                  "empresa persistem no arquivo local do servidor."
                  if store.modo == "demonstracao" else None),
        "banco": MONGO_DB if store.modo == "mongodb" else None,
        "erro_mongo": store.erro_mongo,
        "erro_registro_local": store.erro_registro_local,
        "produtos": len(store.listar_produtos()),
        "pedidos": len(store.listar_pedidos()),
        "entregadores": len(store.listar_entregadores()),
        "impressao_pendentes": len(_fila_impressao()),
        "loja": _visao_loja(),
    })



# --------------------------------------------------------------------------
# Abertura/fechamento da loja (manual, pelo caixa) + telefone do cliente
# --------------------------------------------------------------------------
LOJA_PADRAO = {
    "aberta": True,
    "mensagem_fechado": "Estamos fechados no momento. Volte no nosso horário de funcionamento!",
    "horario_texto": "",
    "alterado_em": None,
    "alterado_por": "",
}


def _config_loja():
    cfg = dict(LOJA_PADRAO)
    cfg.update(store.obter_config_loja() or {})
    cfg["aberta"] = parse_bool(cfg.get("aberta"), True)
    return cfg


def _visao_loja(cfg=None):
    cfg = cfg or _config_loja()
    return {"aberta": bool(cfg.get("aberta", True)),
            "mensagem_fechado": cfg.get("mensagem_fechado") or LOJA_PADRAO["mensagem_fechado"],
            "horario_texto": cfg.get("horario_texto") or "",
            "alterado_em": cfg.get("alterado_em") or cfg.get("atualizado_em"),
            "alterado_por": cfg.get("alterado_por") or ""}


@app.route("/api/loja", methods=["GET"])
@app.route("/api/config/loja", methods=["GET"])
def api_loja_obter():
    """Estado da loja para cardápio e caixa (aberta/fechada + mensagem)."""
    return jsonify({"ok": True, "loja": _visao_loja()})


@app.route("/api/config/loja", methods=["POST", "PUT"])
def api_loja_salvar():
    """Caixa abre/fecha a loja e edita mensagem/horário (texto)."""
    dados = request.get_json(silent=True) or {}
    cfg = _config_loja()
    if "aberta" in dados:
        cfg["aberta"] = parse_bool(dados.get("aberta"), True)
    if "mensagem_fechado" in dados:
        cfg["mensagem_fechado"] = str(dados.get("mensagem_fechado") or "").strip()[:240] \
            or LOJA_PADRAO["mensagem_fechado"]
    if "horario_texto" in dados:
        cfg["horario_texto"] = str(dados.get("horario_texto") or "").strip()[:120]
    cfg["alterado_em"] = datetime.now(timezone.utc).isoformat()
    cfg["alterado_por"] = str(dados.get("alterado_por") or "caixa").strip()[:60] or "caixa"
    salva = store.salvar_config_loja(cfg)
    return jsonify({"ok": True, "loja": _visao_loja(salva)})


# --------------------------------------------------------------------------
# Cadastro da empresa + consulta CNPJ (ReceitaWS) — primeiro acesso
# (mesma tela em que o dono cria a senha; NÃO fica na aba Ajustes)
# Sem RECEITAWS_TOKEN usa a API pública (sem autenticação, limite baixo,
# só cache da ReceitaWS). Com o token SÓ na variável de ambiente
# RECEITAWS_TOKEN usa a API comercial (/days/30, Bearer). O token nunca
# vai para código, tela, log ou zip. Erro na consulta nunca trava o
# cadastro: tudo continua editável na mão e o manual manda.
# --------------------------------------------------------------------------
CADASTRO_LOJA_PADRAO = {
    "cnpj": "", "nome_fantasia": "", "razao_social": "", "endereco": "",
    "municipio": "", "uf": "", "telefone": "", "email": "",
    # guardados da consulta, sem campo duplicado na tela (resuminho):
    "situacao_cadastral": "", "simples_optante": None,
    "simei_optante": None, "atividade_principal": {"code": "", "text": ""},
    "cnpj_ultima_atualizacao": "",
}
_cnpj_cache = {}  # cnpj -> (epoch, empresa) — cache em memória, 24h
_cnpj_cache_lock = threading.Lock()
CNPJ_CACHE_SEGUNDOS = 24 * 3600


def _config_cadastro_loja():
    cfg = dict(CADASTRO_LOJA_PADRAO)
    cfg["atividade_principal"] = dict(
        CADASTRO_LOJA_PADRAO["atividade_principal"])
    cfg.update(store.obter_config_cadastro_loja() or {})
    if not isinstance(cfg.get("atividade_principal"), dict):
        cfg["atividade_principal"] = {"code": "",
                                      "text": str(cfg.get(
                                          "atividade_principal") or "")}
    return cfg


def _validar_cnpj(valor):
    """14 dígitos + dígitos verificadores. Devolve só dígitos ou None."""
    digitos = re.sub(r"\D", "", str(valor or ""))
    if len(digitos) != 14 or len(set(digitos)) == 1:
        return None
    for pos in (12, 13):
        pesos = list(range(pos - 7, 1, -1)) + list(range(9, 1, -1))
        soma = sum(int(d) * peso for d, peso in zip(digitos[:pos], pesos))
        resto = soma % 11
        esperado = 0 if resto < 2 else 11 - resto
        if int(digitos[pos]) != esperado:
            return None
    return digitos


def _formatar_cnpj(digitos):
    d = re.sub(r"\D", "", str(digitos or ""))
    if len(d) != 14:
        return d
    return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"


def _optante(valor):
    if isinstance(valor, dict):
        valor = valor.get("optante")
    if isinstance(valor, bool):
        return valor
    if valor is None or valor == "":
        return None
    return parse_bool(valor, False)


def _empresa_receitaws(dados, cnpj):
    """Normaliza o retorno oficial da ReceitaWS p/ o cadastro da loja."""
    atividade = {}
    lista = dados.get("atividade_principal") or []
    if isinstance(lista, list) and lista and isinstance(lista[0], dict):
        atividade = lista[0]
    elif isinstance(lista, dict):
        atividade = lista
    logradouro = str(dados.get("logradouro") or "").strip()
    numero = str(dados.get("numero") or "").strip()
    complemento = str(dados.get("complemento") or "").strip()
    bairro = str(dados.get("bairro") or "").strip()
    cep = re.sub(r"\D", "", str(dados.get("cep") or ""))
    if len(cep) == 8:
        cep = cep[:5] + "-" + cep[5:]
    endereco = logradouro
    if numero:
        endereco += (", " if endereco else "") + numero
    if complemento:
        endereco += (" - " if endereco else "") + complemento
    if bairro:
        endereco += (" - " if endereco else "") + bairro
    if cep:
        endereco += (" - CEP " if endereco else "CEP ") + cep
    razao = str(dados.get("nome") or "").strip()
    return {
        "cnpj": _formatar_cnpj(cnpj),
        "nome_fantasia": str(dados.get("fantasia") or "").strip() or razao,
        "razao_social": razao,
        "endereco": endereco,
        "municipio": str(dados.get("municipio") or "").strip(),
        "uf": str(dados.get("uf") or "").strip().upper()[:2],
        "telefone": str(dados.get("telefone") or "").strip(),
        "email": str(dados.get("email") or "").strip(),
        "situacao_cadastral": str(dados.get("situacao") or "").strip(),
        "simples_optante": _optante(dados.get("simples")),
        "simei_optante": _optante(dados.get("simei")),
        "atividade_principal": {
            "code": str(atividade.get("code") or "").strip(),
            "text": str(atividade.get("text") or "").strip()},
        "cnpj_ultima_atualizacao": str(
            dados.get("ultima_atualizacao") or "").strip(),
    }


def _consultar_receitaws(cnpj):
    """Devolve (empresa, fonte) ou (None, (mensagem, http))."""
    agora = time.time()
    with _cnpj_cache_lock:
        guardado = _cnpj_cache.get(cnpj)
        if guardado and agora - guardado[0] < CNPJ_CACHE_SEGUNDOS:
            return dict(guardado[1]), "cache"
    token = os.environ.get("RECEITAWS_TOKEN", "").strip()
    if token:
        url = f"https://receitaws.com.br/v1/cnpj/{cnpj}/days/30"
    else:
        url = f"https://receitaws.com.br/v1/cnpj/{cnpj}"
    cabecalhos = {"Accept": "application/json",
                  "User-Agent": "Adega-servidor/1.0"}
    if token:
        cabecalhos["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=cabecalhos, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            corpo = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            return None, ("Limite de consultas da ReceitaWS atingido "
                          "(API pública: poucas por minuto). Espere um "
                          "minuto e tente de novo — ou preencha na mão.",
                          429)
        if exc.code == 402:
            return None, ("A cota da ReceitaWS acabou (sem créditos no "
                          "plano comercial). Preencha na mão ou confira "
                          "a conta da ReceitaWS.", 402)
        if exc.code == 404:
            return None, ("CNPJ não encontrado na ReceitaWS. Confira os "
                          "números ou preencha na mão.", 404)
        if exc.code in (400, 422):
            return None, ("CNPJ inválido para a ReceitaWS. Confira os "
                          "14 dígitos ou preencha na mão.", 400)
        if exc.code == 504:
            return None, ("A ReceitaWS demorou demais para responder "
                          "(timeout). Tente de novo ou preencha na mão.",
                          504)
        return None, ("A ReceitaWS respondeu com erro "
                      f"(HTTP {exc.code}). Tente de novo ou preencha "
                      "na mão.", 502)
    except Exception:
        return None, ("Não consegui falar com a ReceitaWS agora (API "
                      "fora do ar ou sem internet no servidor). "
                      "Preencha na mão ou tente de novo.", 502)
    try:
        dados = json.loads(corpo)
    except Exception:
        return None, ("A ReceitaWS respondeu de um jeito estranho. "
                      "Tente de novo ou preencha na mão.", 502)
    if not isinstance(dados, dict) or str(
            dados.get("status") or "").upper() != "OK":
        mensagem = str((dados or {}).get("message") or "").lower()
        if "inv" in mensagem:
            return None, ("CNPJ inválido para a ReceitaWS. Confira os "
                          "14 dígitos ou preencha na mão.", 400)
        if "encontr" in mensagem or "not found" in mensagem:
            return None, ("CNPJ não encontrado na ReceitaWS. Confira "
                          "os números ou preencha na mão.", 404)
        if "limite" in mensagem or "too many" in mensagem:
            return None, ("Limite de consultas da ReceitaWS atingido. "
                          "Espere um minuto e tente de novo — ou "
                          "preencha na mão.", 429)
        return None, ("A ReceitaWS não conseguiu consultar esse CNPJ "
                      "agora. Tente de novo ou preencha na mão.", 502)
    empresa = _empresa_receitaws(dados, cnpj)
    with _cnpj_cache_lock:
        _cnpj_cache[cnpj] = (agora, dict(empresa))
    return empresa, "receitaws"


@app.route("/api/config/cadastro-loja", methods=["GET"])
def api_cadastro_loja_obter():
    return jsonify({"ok": True, "cadastro": _config_cadastro_loja()})


def _preparar_cadastro_loja(dados):
    """Valida/monta o cadastro da empresa sem salvar. Devolve (cfg, None)
    ou (None, mensagem). Manual manda; resumo fiscal só entra se vier
    junto (consulta do mesmo CNPJ)."""
    cfg = _config_cadastro_loja()
    cnpj_bruto = str(dados.get("cnpj") or "").strip()
    if cnpj_bruto:
        cnpj = _validar_cnpj(cnpj_bruto)
        if not cnpj:
            return None, ("CNPJ inválido: confira os 14 dígitos "
                          "(dígito verificador não bate).")
        if _validar_cnpj(cfg.get("cnpj")) != cnpj and \
                "situacao_cadastral" not in dados:
            # CNPJ trocado na mão sem nova consulta: resumo antigo sai.
            for campo in ("situacao_cadastral", "cnpj_ultima_atualizacao"):
                cfg[campo] = ""
            cfg["simples_optante"] = None
            cfg["simei_optante"] = None
            cfg["atividade_principal"] = {"code": "", "text": ""}
        cfg["cnpj"] = _formatar_cnpj(cnpj)
    else:
        cfg["cnpj"] = ""
    limites = {"nome_fantasia": 120, "razao_social": 160,
               "endereco": 240, "municipio": 80, "telefone": 30,
               "email": 120, "situacao_cadastral": 40,
               "cnpj_ultima_atualizacao": 40}
    for campo, limite in limites.items():
        if campo in dados:
            cfg[campo] = str(dados.get(campo) or "").strip()[:limite]
    if "uf" in dados:
        cfg["uf"] = re.sub(r"[^A-Za-z]", "",
                           str(dados.get("uf") or "")).upper()[:2]
    if cfg.get("email") and "@" not in cfg["email"]:
        return None, "E-mail estranho: confira ou deixe em branco."
    for campo in ("simples_optante", "simei_optante"):
        if campo in dados:
            cfg[campo] = _optante(dados.get(campo))
    if "atividade_principal" in dados:
        atividade = dados.get("atividade_principal")
        if isinstance(atividade, dict):
            cfg["atividade_principal"] = {
                "code": str(atividade.get("code") or "").strip()[:20],
                "text": str(atividade.get("text") or "").strip()[:200]}
        else:
            cfg["atividade_principal"] = {
                "code": "", "text": str(atividade or "").strip()[:200]}
    return cfg, None


@app.route("/api/config/cadastro-loja", methods=["POST", "PUT"])
def api_cadastro_loja_salvar():
    # Rota mantida (dono logado) p/ não perder o dado já salvo; a tela do
    # cadastro é o primeiro acesso, não mais a aba Ajustes.
    dados = request.get_json(silent=True) or {}
    cfg, problema = _preparar_cadastro_loja(dados)
    if problema:
        return erro(problema)
    store.salvar_config_cadastro_loja(cfg)
    return jsonify({"ok": True, "cadastro": _config_cadastro_loja(),
                    "mensagem": "Cadastro da loja salvo."})


@app.route("/api/config/cnpj/<cnpj>", methods=["GET"])
def api_consultar_cnpj(cnpj):
    """Dono logado ou primeiro acesso ainda sem senha (before_request).
    Não salva nada: devolve p/ a tela preencher; quem manda é o manual,
    salvo junto ao criar a senha."""
    digitos = _validar_cnpj(cnpj)
    if not digitos:
        return erro("CNPJ inválido: confira os 14 dígitos "
                    "(dígito verificador não bate).")
    empresa, fonte = _consultar_receitaws(digitos)
    if empresa is None:
        mensagem, codigo = fonte
        return erro(mensagem, codigo)
    return jsonify({"ok": True, "empresa": empresa, "fonte": fonte,
                    "comercial": bool(os.environ.get(
                        "RECEITAWS_TOKEN", "").strip())})


def normalizar_telefone(valor):
    """Valida telefone BR simples e devolve formatado, ou None.

    Aceita com/sem máscara e com/sem +55. Exige DDD + 8 dígitos (fixo)
    ou DDD + 9 dígitos começando com 9 (celular/WhatsApp)."""
    digitos = "".join(c for c in str(valor or "") if c.isdigit())
    if len(digitos) in (12, 13) and digitos.startswith("55"):
        digitos = digitos[2:]
    if len(digitos) not in (10, 11):
        return None
    ddd, numero = digitos[:2], digitos[2:]
    if not (11 <= int(ddd) <= 99):
        return None
    if len(numero) == 9 and not numero.startswith("9"):
        return None
    if len(numero) == 8:
        return f"({ddd}) {numero[:4]}-{numero[4:]}"
    return f"({ddd}) {numero[:5]}-{numero[5:]}"


# --------------------------------------------------------------------------
# Mercado Pago — configuração (caixa), checkout (cardápio) e webhook
# Checkout Pro: POST /checkout/preferences; consulta: GET /v1/payments/<id>.
# Cobrança na conta do lojista configurada. Sem split/marketplace fee.
# --------------------------------------------------------------------------
MP_API = "https://api.mercadopago.com"
MP_PADRAO = {
    "ativo": False, "access_token": "", "public_key": "", "nome_loja": "",
    "url_publica": "", "modo": "teste",
    "metodos": {"pix": True, "credito": True, "debito": True, "boleto": False},
    "parcelas_max": 12, "parcelado_sem_juros": False,
    # Taxas estimadas da operadora (%). Conferir na conta do Mercado
    # Pago: variam por parcela e prazo de recebimento. A taxa entra no
    # valor que o cliente paga no cartão (gross-up), dono recebe cheio.
    "taxa_debito_percent": 1.99,
    "taxa_credito_1x_percent": 4.99,
    "taxa_credito_parcela_extra_percent": 1.50,
}


def _config_mp():
    cfg = dict(MP_PADRAO)
    cfg["metodos"] = dict(MP_PADRAO["metodos"])
    salva = store.obter_config_mp() or {}
    for k, v in salva.items():
        if k == "metodos" and isinstance(v, dict):
            cfg["metodos"].update({m: bool(v.get(m, cfg["metodos"][m]))
                                   for m in cfg["metodos"]})
        elif k in cfg:
            cfg[k] = v
    cfg["parcelas_max"] = max(1, min(12, int(cfg.get("parcelas_max") or 12)))
    for campo in ("taxa_debito_percent", "taxa_credito_1x_percent",
                  "taxa_credito_parcela_extra_percent"):
        try:
            cfg[campo] = float(cfg.get(campo) or 0)
        except (TypeError, ValueError):
            cfg[campo] = 0.0
    return cfg


def _mp_configurado(cfg=None):
    cfg = cfg or _config_mp()
    return bool(cfg.get("ativo") and (cfg.get("access_token") or "").strip())


def _mascarar_token(token):
    token = (token or "").strip()
    if not token:
        return ""
    return "••••" + token[-4:] if len(token) > 4 else "••••"


def _visao_config_mp(cfg):
    """Para a tela do caixa: token NUNCA volta inteiro, só mascarado."""
    return {
        "ativo": bool(cfg.get("ativo")),
        "configurado": _mp_configurado(cfg),
        "access_token_mascarado": _mascarar_token(cfg.get("access_token")),
        "tem_access_token": bool((cfg.get("access_token") or "").strip()),
        "public_key": cfg.get("public_key") or "",
        "nome_loja": cfg.get("nome_loja") or "",
        "url_publica": cfg.get("url_publica") or "",
        "modo": cfg.get("modo") or "teste",
        "metodos": cfg["metodos"],
        "parcelas_max": cfg["parcelas_max"],
        "parcelado_sem_juros": bool(cfg.get("parcelado_sem_juros")),
        "taxa_debito_percent": cfg["taxa_debito_percent"],
        "taxa_credito_1x_percent": cfg["taxa_credito_1x_percent"],
        "taxa_credito_parcela_extra_percent":
            cfg["taxa_credito_parcela_extra_percent"],
        # endereços para copiar e colar no painel do Mercado Pago
        "webhook_url": ((cfg.get("url_publica") or "").rstrip("/")
                        + "/webhook/mercadopago")
                       if cfg.get("url_publica") else "",
        "retorno_url": ((cfg.get("url_publica") or "").rstrip("/")
                        + "/pagamento/retorno/sucesso")
                       if cfg.get("url_publica") else "",
    }


def taxa_cartao_percent(cfg, metodo, parcelas=1):
    """Taxa (%) do cartão online conforme método/parcelas configurados."""
    if metodo == "debito":
        return float(cfg.get("taxa_debito_percent") or 0)
    if metodo == "credito":
        base = float(cfg.get("taxa_credito_1x_percent") or 0)
        extra = float(cfg.get("taxa_credito_parcela_extra_percent") or 0)
        return base + extra * max(0, int(parcelas or 1) - 1)
    return 0.0  # Pix/boleto no Mercado Pago: sem gross-up de cartão


def total_com_taxa(valor_pedido, taxa_percent):
    """Valor que o cliente paga para o dono receber valor_pedido após a
    taxa: total = pedido / (1 - taxa/100), centavo para cima."""
    taxa = float(taxa_percent or 0)
    if taxa <= 0:
        return dinheiro(valor_pedido)
    if taxa >= 100:
        raise ValueError("Taxa do cartão inválida (100% ou mais).")
    bruto = float(valor_pedido) / (1 - taxa / 100.0)
    return math.ceil(bruto * 100 - 1e-9) / 100.0


# --------------------------------------------------------------------------
# Pix direto na conta do dono (bloco verde) — BR Code com CRC16
# Salvar o Pix NÃO mexe no Mercado Pago, e vice-versa (documentos
# separados na coleção config). Pix direto NÃO confirma sozinho: o dono
# confere o dinheiro na conta e confirma no caixa com o código do pedido.
# --------------------------------------------------------------------------
PIX_PADRAO = {"ativo": False, "chave": "", "nome": "", "cidade": ""}


def _config_pix():
    cfg = dict(PIX_PADRAO)
    salva = store.obter_config_pix() or {}
    for k in PIX_PADRAO:
        if k in salva:
            cfg[k] = salva[k]
    cfg["ativo"] = parse_bool(cfg.get("ativo"), False)
    return cfg


def _pix_configurado(cfg=None):
    cfg = cfg or _config_pix()
    return bool(cfg.get("ativo") and (cfg.get("chave") or "").strip())


def _visao_config_pix(cfg):
    """Para a tela do caixa (o dono vê a própria chave para conferir)."""
    return {"ativo": bool(cfg.get("ativo")),
            "configurado": _pix_configurado(cfg),
            "chave": cfg.get("chave") or "",
            "nome": cfg.get("nome") or "",
            "cidade": cfg.get("cidade") or ""}


def _sem_acento_brcode(texto, limite):
    texto = unicodedata.normalize("NFKD", str(texto or ""))
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = re.sub(r"[^A-Za-z0-9 ]", "", texto).strip().upper()
    return (texto or "RECEBEDOR")[:limite]


def _tlv(campo, valor):
    return f"{campo}{len(valor):02d}{valor}"


def _crc16(payload):
    crc = 0xFFFF
    for byte in payload.encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return f"{crc:04X}"


def gerar_pix_copia_e_cola(chave, nome, cidade, valor, txid):
    """BR Code Pix estático com valor certo. txid: letras/números, até 25."""
    chave = str(chave).strip()
    txid = re.sub(r"[^A-Za-z0-9]", "", str(txid or ""))[:25] or "PEDIDO"
    conta = _tlv("00", "br.gov.bcb.pix") + _tlv("01", chave)
    payload = (
        _tlv("00", "01")
        + _tlv("26", conta)
        + _tlv("52", "0000")
        + _tlv("53", "986")
        + _tlv("54", f"{float(valor):.2f}")
        + _tlv("58", "BR")
        + _tlv("59", _sem_acento_brcode(nome, 25))
        + _tlv("60", _sem_acento_brcode(cidade, 15))
        + _tlv("62", _tlv("05", txid))
        + "6304"
    )
    return payload + _crc16(payload)


def _qr_png(texto):
    """PNG do QR Code. Requer pacote qrcode (requirements.txt)."""
    import qrcode
    img = qrcode.make(texto, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


CODIGO_PAGAMENTO_ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sem I,L,O,0,1


def gerar_codigo_pagamento():
    """Código curto e único do pedido, para o anti-calote do Pix direto
    (diferente do código de 4 dígitos da entrega)."""
    while True:
        codigo = "".join(secrets.choice(CODIGO_PAGAMENTO_ALFABETO)
                         for _ in range(6))
        if not any(p.get("codigo_pagamento") == codigo
                   for p in store.listar_pedidos()):
            return codigo


@app.route("/api/config/pix", methods=["GET"])
def api_config_pix_obter():
    return jsonify({"ok": True, "config": _visao_config_pix(_config_pix()),
                    "modo_servidor": store.modo})


@app.route("/api/config/pix", methods=["POST", "PUT"])
def api_config_pix_salvar():
    """Salva SÓ o bloco verde (Pix direto). Não toca no Mercado Pago."""
    dados = request.get_json(silent=True) or {}
    cfg = _config_pix()
    if "ativo" in dados:
        cfg["ativo"] = parse_bool(dados.get("ativo"), False)
    for campo in ("chave", "nome", "cidade"):
        if campo in dados:
            cfg[campo] = str(dados.get(campo) or "").strip()
    if cfg["ativo"] and not cfg["chave"]:
        return erro("Para ativar o Pix direto, informe a chave Pix do dono.")
    if cfg["ativo"] and not cfg["nome"]:
        return erro("Informe o nome do recebedor (igual está no banco).")
    if cfg["ativo"] and not cfg["cidade"]:
        return erro("Informe a cidade do recebedor.")
    salva = store.salvar_config_pix(cfg)
    return jsonify({"ok": True, "config": _visao_config_pix(_config_pix()),
                    "atualizado_em": (salva or {}).get("atualizado_em")})


def _mp_http(metodo, caminho, token, corpo=None):
    """Chamada à API do Mercado Pago (isolada para poder testar com mock).

    Retorna (status_http, json). Nunca registra o token em log."""
    dados = json.dumps(corpo).encode() if corpo is not None else None
    req = urllib.request.Request(
        MP_API + caminho, data=dados, method=metodo,
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        except Exception:
            return exc.code, {}


def _tipos_excluidos(cfg):
    """Método desligado no caixa -> excluded_payment_types do Checkout Pro."""
    m = cfg["metodos"]
    excluidos = []
    if not m.get("pix"):
        excluidos.append({"id": "bank_transfer"})   # Pix
    if not m.get("credito"):
        excluidos.append({"id": "credit_card"})
    if not m.get("debito"):
        excluidos.append({"id": "debit_card"})
    if not m.get("boleto"):
        excluidos.append({"id": "ticket"})          # boleto
    return excluidos


def _montar_preferencia_mp(pedido, cfg, base_url):
    """Checkout Pro com o total JÁ com a taxa do cartão incluída
    (gross-up): o cliente paga a taxa, o dono recebe o valor do pedido.
    Método/parcelas vêm do pedido; sem escolha, vale a config do caixa."""
    pagamento = pedido.get("pagamento") or {}
    metodo = pagamento.get("metodo_mp") or ""
    parcelas = int(pagamento.get("parcelas") or 1)
    total_cliente = float(pagamento.get("total_cliente")
                          or pedido.get("total") or 0)
    titulo = f"Pedido #{pedido.get('numero')} — Adega"
    ads_total = sum(float(a.get("preco") or 0)
                    for item in pedido.get("itens", [])
                    for a in item.get("adicionais") or [])
    if ads_total:
        titulo += " (com adicionais)"
    itens = [{"title": titulo[:120], "quantity": 1,
              "unit_price": dinheiro(total_cliente), "currency_id": "BRL"}]
    base = (cfg.get("url_publica") or base_url or "").rstrip("/")
    if metodo in ("credito", "debito", "pix", "boleto"):
        excluidos = []
        if metodo != "pix":
            excluidos.append({"id": "bank_transfer"})
        if metodo != "credito":
            excluidos.append({"id": "credit_card"})
        if metodo != "debito":
            excluidos.append({"id": "debit_card"})
        if metodo != "boleto":
            excluidos.append({"id": "ticket"})
        installments = parcelas if metodo == "credito" else 1
    else:
        excluidos = _tipos_excluidos(cfg)
        installments = cfg["parcelas_max"]
    pref = {
        "items": itens,
        "external_reference": str(pedido["id"]),
        "payment_methods": {
            "excluded_payment_types": excluidos,
            "installments": installments,
            "default_installments": installments if metodo == "credito" else 1,
        },
        "back_urls": {
            "success": f"{base}/pagamento/retorno/sucesso?pedido={pedido['id']}",
            "pending": f"{base}/pagamento/retorno/pendente?pedido={pedido['id']}",
            "failure": f"{base}/pagamento/retorno/falha?pedido={pedido['id']}",
        },
        "metadata": {"pedido_numero": pedido.get("numero"),
                     "valor_pedido_sem_taxa": pedido.get("total"),
                     "taxa_valor": pagamento.get("taxa_valor")},
    }
    if (cfg.get("nome_loja") or "").strip():
        pref["statement_descriptor"] = cfg["nome_loja"].strip()[:22]
    if base.startswith("https://"):
        pref["auto_return"] = "approved"
        # Webhook só com URL pública: o Mercado Pago precisa alcançar o servidor
        pref["notification_url"] = f"{base}/webhook/mercadopago"
    return pref


def _criar_checkout_mp(pedido, cfg, base_url):
    """Cria a preferência e devolve (init_point, preference_id)."""
    status, resp = _mp_http("POST", "/checkout/preferences",
                            cfg["access_token"].strip(),
                            _montar_preferencia_mp(pedido, cfg, base_url))
    init_point = resp.get("init_point") or resp.get("sandbox_init_point")
    if status not in (200, 201) or not init_point:
        raise RuntimeError(
            "O Mercado Pago recusou a criação do checkout "
            f"(HTTP {status}). Confira Access Token, métodos e parcelas "
            "na aba Ajustes do caixa.")
    return init_point, resp.get("id")


@app.route("/api/config/mercadopago", methods=["GET"])
def api_config_mp_obter():
    return jsonify({"ok": True, "config": _visao_config_mp(_config_mp()),
                    "modo_servidor": store.modo})


@app.route("/api/config/mercadopago", methods=["POST", "PUT"])
def api_config_mp_salvar():
    dados = request.get_json(silent=True) or {}
    cfg = _config_mp()
    if "ativo" in dados:
        cfg["ativo"] = parse_bool(dados.get("ativo"), False)
    token = (dados.get("access_token") or "").strip()
    # Campo vazio/mascarado = manter o token já salvo (ele nunca volta p/ tela)
    if dados.get("remover_token"):
        cfg["access_token"] = ""
    elif token and "•" not in token:
        cfg["access_token"] = token
    for campo in ("public_key", "nome_loja", "url_publica"):
        if campo in dados:
            cfg[campo] = str(dados.get(campo) or "").strip()
    cfg["url_publica"] = cfg["url_publica"].rstrip("/")
    if dados.get("modo") in ("teste", "producao"):
        cfg["modo"] = dados["modo"]
    if isinstance(dados.get("metodos"), dict):
        for m in cfg["metodos"]:
            if m in dados["metodos"]:
                cfg["metodos"][m] = parse_bool(dados["metodos"][m], False)
    if "parcelas_max" in dados:
        try:
            cfg["parcelas_max"] = max(1, min(12, int(dados["parcelas_max"])))
        except (TypeError, ValueError):
            return erro("Parcelas máximas: informe um número de 1 a 12.")
    if "parcelado_sem_juros" in dados:
        cfg["parcelado_sem_juros"] = parse_bool(
            dados.get("parcelado_sem_juros"), False)
    for campo in ("taxa_debito_percent", "taxa_credito_1x_percent",
                  "taxa_credito_parcela_extra_percent"):
        if campo in dados:
            try:
                valor = parse_valor(dados[campo])
            except (TypeError, ValueError):
                return erro("Taxa inválida: informe a porcentagem, ex.: 4,99.")
            if valor < 0 or valor >= 50:
                return erro("Taxa precisa ficar entre 0% e 50%.")
            cfg[campo] = valor
    if cfg["ativo"] and not cfg["access_token"]:
        return erro("Para ativar o Mercado Pago, informe o Access Token "
                    "da conta do lojista.")
    if cfg["ativo"] and not any(cfg["metodos"].values()):
        return erro("Ative pelo menos um método de pagamento "
                    "(Pix, crédito, débito ou boleto).")
    salva = store.salvar_config_mp(cfg)
    return jsonify({"ok": True, "config": _visao_config_mp(_config_mp()),
                    "atualizado_em": (salva or {}).get("atualizado_em")})


@app.route("/api/config/mercadopago/testar", methods=["POST"])
def api_config_mp_testar():
    """Valida a credencial sem criar cobrança (GET /users/me)."""
    dados = request.get_json(silent=True) or {}
    token = (dados.get("access_token") or "").strip()
    if not token or "•" in token:
        token = (_config_mp().get("access_token") or "").strip()
    if not token:
        return erro("Sem Access Token para testar: cole o token do "
                    "Mercado Pago Developers e salve/teste de novo.")
    if len(token) < 20 or " " in token:
        return erro("Access Token com formato estranho: confira se copiou "
                    "inteiro, sem espaços.")
    try:
        status, resp = _mp_http("GET", "/users/me", token)
    except Exception:
        return erro("Não consegui falar com o Mercado Pago agora "
                    "(sem internet no servidor?). Tente de novo.", 502)
    if status != 200:
        return erro(f"O Mercado Pago recusou essa credencial (HTTP {status}). "
                    "Confira se é o Access Token da aplicação certa "
                    "(teste ou produção).", 400)
    return jsonify({"ok": True,
                    "mensagem": "Credencial aceita pelo Mercado Pago"
                                + (f" — conta: {resp.get('nickname')}"
                                   if resp.get("nickname") else "") + ".",
                    "conta": resp.get("nickname"),
                    "site_id": resp.get("site_id")})


@app.route("/api/cardapio/pagamentos", methods=["GET"])
def api_cardapio_pagamentos():
    """O que o cardápio pode mostrar ao cliente (sem token nem chave Pix)."""
    cfg = _config_mp()
    pix = _config_pix()
    return jsonify({"ok": True,
                    "pix_direto": {
                        "ativo": _pix_configurado(pix),
                        "nome": pix.get("nome") or "",
                        "cidade": pix.get("cidade") or "",
                    },
                    "mercadopago": {
                        "ativo": _mp_configurado(cfg),
                        "metodos": cfg["metodos"],
                        "parcelas_max": cfg["parcelas_max"],
                        "parcelado_sem_juros":
                            bool(cfg.get("parcelado_sem_juros")),
                        "nome_loja": cfg.get("nome_loja") or "",
                        "public_key": cfg.get("public_key") or "",
                        "taxa_debito_percent": cfg["taxa_debito_percent"],
                        "taxa_credito_1x_percent":
                            cfg["taxa_credito_1x_percent"],
                        "taxa_credito_parcela_extra_percent":
                            cfg["taxa_credito_parcela_extra_percent"],
                    }})


@app.route("/pagamento/retorno/<resultado>")
def pagamento_retorno(resultado):
    if resultado not in ("sucesso", "pendente", "falha"):
        resultado = "pendente"
    pedido_id = (request.args.get("pedido")
                 or request.args.get("external_reference") or "")
    return render_template("pagamento_retorno.html", resultado=resultado,
                           pedido_id=pedido_id)


@app.route("/api/pedidos/<pedido_id>/mercadopago/checkout", methods=["POST"])
def api_checkout_mp(pedido_id):
    """(Re)gera o link de checkout de um pedido aguardando pagamento."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    cfg = _config_mp()
    if not _mp_configurado(cfg):
        return erro("Mercado Pago não está ativado/configurado no caixa.", 409)
    if (pedido.get("pagamento") or {}).get("forma") != "mercadopago":
        return erro("Este pedido não é de pagamento online "
                    "(Mercado Pago).", 409)
    if pedido.get("pagamento_status") == "aprovado":
        return erro("Este pedido já está pago.", 409)
    if pedido.get("status") == "cancelado":
        return erro("Este pedido foi cancelado.", 409)
    try:
        init_point, pref_id = _criar_checkout_mp(pedido, cfg, request.url_root)
    except Exception as exc:
        return erro(str(exc), 502)
    mp = dict(pedido.get("pagamento_mp") or {})
    mp.update({"preference_id": pref_id, "checkout_url": init_point})
    atualizado = store.atualizar_pedido(pedido_id, {
        "pagamento_status": "aguardando", "pagamento_mp": mp})
    return jsonify({"ok": True, "checkout_url": init_point,
                    "pedido": atualizado})


_MP_STATUS = {"approved": "aprovado", "pending": "pendente",
              "in_process": "pendente", "in_mediation": "pendente",
              "authorized": "pendente", "rejected": "recusado",
              "cancelled": "cancelado", "refunded": "cancelado",
              "charged_back": "cancelado"}


@app.route("/webhook/mercadopago", methods=["POST"])
def webhook_mercadopago():
    """Notificação do Mercado Pago: NUNCA confia só no corpo — consulta
    o pagamento na API e casa pelo external_reference (= id do pedido)."""
    dados = request.get_json(silent=True) or {}
    pagamento_id = ((dados.get("data") or {}).get("id")
                    or dados.get("id")
                    or request.args.get("data.id")
                    or request.args.get("id"))
    tipo = dados.get("type") or dados.get("topic") or request.args.get("type")
    if not pagamento_id or (tipo and tipo not in ("payment", "pagamento")):
        return jsonify({"ok": True, "ignorado": True}), 200
    cfg = _config_mp()
    if not (cfg.get("access_token") or "").strip():
        return jsonify({"ok": True, "ignorado": "sem token configurado"}), 200
    try:
        status_http, pag = _mp_http("GET", f"/v1/payments/{pagamento_id}",
                                    cfg["access_token"].strip())
    except Exception:
        return jsonify({"ok": False, "erro": "consulta falhou"}), 502
    if status_http != 200:
        return jsonify({"ok": True, "ignorado": f"pagamento HTTP {status_http}"}), 200
    pedido = store.obter_pedido(str(pag.get("external_reference") or ""))
    if not pedido:
        return jsonify({"ok": True, "ignorado": "pedido não encontrado"}), 200
    if pedido.get("status") == "cancelado":
        return jsonify({"ok": True,
                        "ignorado": "pedido cancelado"}), 200
    novo = _MP_STATUS.get(str(pag.get("status") or ""), "pendente")
    ja_estava_aprovado = pedido.get("pagamento_status") == "aprovado"
    mp = dict(pedido.get("pagamento_mp") or {})
    mp.update({
        "payment_id": str(pag.get("id") or pagamento_id),
        "status_mp": pag.get("status"),
        "metodo": pag.get("payment_method_id"),
        "tipo_metodo": pag.get("payment_type_id"),
        "parcelas": pag.get("installments"),
        "valor": pag.get("transaction_amount"),
        "atualizado_em": datetime.now(timezone.utc).isoformat(),
    })
    store.atualizar_pedido(pedido["id"], {
        "pagamento_status": novo, "pagamento_mp": mp})
    if novo == "aprovado":
        # baixa o estoque uma vez só (reserva vira venda paga)
        pedido = store.obter_pedido(pedido["id"]) or pedido
        pedido["pagamento_status"] = "aguardando"
        confirmado = _confirmar_pagamento(pedido, "webhook_mercadopago")
        if not ja_estava_aprovado:
            _notificar_pagamento_aprovado(confirmado or pedido)
    return jsonify({"ok": True, "pedido_numero": pedido.get("numero"),
                    "pagamento_status": novo}), 200


# --------------------------------------------------------------------------
# API — produtos / estoque
# Custo/lucro são internos: só aparecem na visão do estoque/caixa
# (/api/produtos). A visão pública do cardápio (/api/cardapio/produtos)
# nunca traz custo, lucro nem a imagem em base64.
# --------------------------------------------------------------------------
# Foto padrão dos copões do seed (sem foto cadastrada no estoque):
# estoque e cardápio mostram a foto do copão, não a capa genérica.
IMAGENS_COPAO = {
    "Copão Vodka + Energético 500ml": "/static/img/copao-vodka-energetico-500.jpg",
    "Copão Vodka + Energético 700ml": "/static/img/copao-vodka-energetico-700.jpg",
    "Copão Whisky + Energético 500ml": "/static/img/copao-whisky-energetico-500.jpg",
    "Copão Whisky + Energético 700ml": "/static/img/copao-whisky-energetico-700.jpg",
    "Copão Gin + Tônica 500ml": "/static/img/copao-gin-tonica-500.jpg",
    "Copão Gin + Energético 700ml": "/static/img/copao-gin-energetico-700.jpg",
}


def _imagem_padrao(produto):
    if not produto:
        return None
    if produto.get("nome") in IMAGENS_COPAO:
        return IMAGENS_COPAO[produto["nome"]]
    if (produto.get("categoria") or "").strip().lower() == "copão":
        return "/static/img/copao-vodka-energetico-500.jpg"
    return None


def _imagem_url(produto):
    if not produto or not produto.get("imagem_base64"):
        return None
    versao = str(produto.get("atualizado_em") or "").replace(":", "").replace("-", "")
    return f"/api/produtos/{produto['id']}/imagem?v={versao}"


def _calculos(produto):
    preco = round(parse_valor(produto.get("preco")), 2)
    custo = round(parse_valor(produto.get("custo")), 2)
    qtd = int(produto.get("quantidade") or 0)
    lucro_un = round(preco - custo, 2)
    return {
        # quanto tem que pagar na compra dessa quantidade
        "pagar_compra": round(custo * qtd, 2),
        "lucro_unidade": lucro_un,
        "margem_percentual": round(lucro_un / preco * 100, 2) if preco else 0.0,
        "markup_percentual": round(lucro_un / custo * 100, 2) if custo else 0.0,
        "valor_estoque_custo": round(custo * qtd, 2),
        "valor_estoque_venda": round(preco * qtd, 2),
        "lucro_potencial": round(lucro_un * qtd, 2),
    }



# --------------------------------------------------------------------------
# Estoque padronizado: unidades, caixa/fardo, reserva, baixa e devolução
# --------------------------------------------------------------------------
def _preset_por_nome(produto):
    """Produto antigo (sem embalagem cadastrada) ganha o preset provável
    pelo nome/categoria. É só o ponto de partida: editável no estoque."""
    nome = _sem_acento_norm(produto.get("nome"))
    categoria = _sem_acento_norm(produto.get("categoria"))
    if "long neck" in nome:
        return 24, "Long neck — caixa com 24"
    if "litrao" in nome:
        return 12, "Litrão — caixa com 12"
    if "600" in nome and ("cerveja" in nome or categoria == "cervejas"):
        return 24, "Garrafa 600 ml — engradado com 24"
    if "2 litros" in nome or "2l" in nome.replace(" ", ""):
        return 6, "Refrigerante 2 L — fardo com 6"
    if "lata" in nome:
        return 12, "Lata — caixa com 12"
    if categoria in ("destilados",):
        return 12, "Destilado — caixa com 12 garrafas"
    if categoria in ("vinhos",):
        return 6, "Vinho/espumante — caixa com 6 garrafas"
    if "cigarro" in nome:
        return 10, "Cigarro — pacote com 10 maços"
    return 1, "Unidade avulsa (sem caixa)"


def _normalizar_composicao(valor):
    """Aceita lista [{nome, quantidade}] ou texto 'Nome x1; Outro x2'."""
    itens = []
    if isinstance(valor, str):
        for parte in re.split(r"[;\n]", valor):
            parte = parte.strip()
            if not parte:
                continue
            m = re.match(r"^(.*?)\s*[xX]\s*(\d+)$", parte)
            if m:
                itens.append({"nome": m.group(1).strip(),
                              "quantidade": int(m.group(2))})
            else:
                itens.append({"nome": parte, "quantidade": 1})
    elif isinstance(valor, list):
        for item in valor:
            if isinstance(item, dict) and (item.get("nome")
                                           or item.get("produto_id")):
                try:
                    qtd = int(item.get("quantidade") or 1)
                except (TypeError, ValueError):
                    qtd = 1
                itens.append({"nome": str(item.get("nome") or "").strip(),
                              "produto_id": item.get("produto_id"),
                              "quantidade": max(1, qtd)})
            elif isinstance(item, str) and item.strip():
                itens.append({"nome": item.strip(), "quantidade": 1})
    return [i for i in itens if i.get("nome") or i.get("produto_id")]


def _composicao_produto(produto):
    """Insumos baixados junto com o produto. Campo cadastrado manda;
    sem campo, Copão com energético baixa 1 lata de energético (se esse
    produto existir no estoque). Dose/garrafa não baixa unidade: a dose
    sai da garrafa aberta, sem controle unitário."""
    if produto.get("composicao") is not None:
        return _normalizar_composicao(produto.get("composicao"))
    nome = _sem_acento_norm(produto.get("nome"))
    categoria = _sem_acento_norm(produto.get("categoria"))
    if categoria == "copao" and "energetico" in nome:
        return [{"nome": "Energético Lata 473ml", "quantidade": 1}]
    return []


def _normalizar_produto_estoque(produto):
    """Campos de estoque com padrão seguro (produto antigo não quebra)."""
    p = dict(produto)
    por_caixa, embalagem = _preset_por_nome(p)
    if not p.get("unidades_por_caixa"):
        p["unidades_por_caixa"] = por_caixa
    try:
        p["unidades_por_caixa"] = max(1, int(p["unidades_por_caixa"]))
    except (TypeError, ValueError):
        p["unidades_por_caixa"] = por_caixa
    if not (p.get("embalagem") or "").strip():
        p["embalagem"] = embalagem
    for campo in ("quantidade", "estoque_minimo", "estoque_meta"):
        try:
            p[campo] = int(p.get(campo) or 0)
        except (TypeError, ValueError):
            p[campo] = 0
    p["fornecedor"] = str(p.get("fornecedor") or "").strip()[:80]
    p["fornecedor_whatsapp"] = re.sub(
        r"\D", "", str(p.get("fornecedor_whatsapp") or ""))[:13]
    p["controla_estoque"] = parse_bool(p.get("controla_estoque"), True)
    p["ncm"] = str(p.get("ncm") or "").strip()
    p["codigo"] = str(p.get("codigo") or "").strip()[:40]
    p["ean"] = re.sub(r"\D", "", str(p.get("ean") or ""))[:14]
    p["composicao"] = _composicao_produto(p)
    return p


# Adicional do Copão -> insumo unitário do estoque (se existir).
_ADICIONAL_INSUMO = {
    "gelo de coco": "Gelo de Coco",
    "gelo de maracuja": "Gelo de Maracujá",
    # "dose extra" sai da garrafa aberta: sem baixa unitária
}


def _movimentos_estoque_itens(itens):
    """O que sai do estoque neste pedido: produto + composição +
    adicionais com insumo, agrupado por produto. Insumo não cadastrado
    ou sem controle é ignorado (não quebra a venda)."""
    movimentos = {}

    def somar(produto, qtd, origem):
        if not produto or qtd <= 0:
            return
        if not parse_bool(produto.get("controla_estoque"), True):
            return
        atual = movimentos.get(produto["id"])
        if atual:
            atual["quantidade"] += qtd
        else:
            movimentos[produto["id"]] = {
                "produto_id": produto["id"], "nome": produto.get("nome"),
                "quantidade": qtd, "origem": origem}

    for item in itens or []:
        qtd_item = int(item.get("quantidade") or 1)
        produto = None
        if item.get("produto_id"):
            produto = store.obter_produto(str(item["produto_id"]))
        if produto is None:
            produto = store.produto_por_nome(item.get("nome") or "")
        if produto:
            item["produto_id"] = produto["id"]
            somar(produto, qtd_item, "produto")
            for insumo in _composicao_produto(produto):
                alvo = None
                if insumo.get("produto_id"):
                    alvo = store.obter_produto(str(insumo["produto_id"]))
                if alvo is None and insumo.get("nome"):
                    alvo = store.produto_por_nome(insumo["nome"])
                if alvo and alvo["id"] != produto["id"]:
                    somar(alvo, int(insumo.get("quantidade") or 1) * qtd_item,
                          f"composição de {produto.get('nome')}")
        for adicional in item.get("adicionais") or []:
            nome_ad = str(adicional.get("nome") or "").strip()
            qtd_ad = 1
            m = re.match(r"^(\d+)\s*x\s+(.*)$", nome_ad, re.IGNORECASE)
            if m:
                qtd_ad = int(m.group(1))
                nome_ad = m.group(2).strip()
            insumo_nome = _ADICIONAL_INSUMO.get(_sem_acento_norm(nome_ad))
            if insumo_nome:
                alvo = store.produto_por_nome(insumo_nome)
                if alvo and (not produto or alvo["id"] != produto["id"]):
                    somar(alvo, qtd_ad * qtd_item, f"adicional {nome_ad}")
    return list(movimentos.values())


def _pedido_aguardando_pagamento(pedido):
    if pedido.get("status") in ("cancelado", "finalizado", "entregue"):
        return False
    return pedido.get("pagamento_status") != "aprovado"


def _reservado_por_produto(pedidos=None):
    """Unidades reservadas em pedidos aguardando pagamento (ainda sem
    baixa). Pedido antigo, sem a marca nova, já tinha baixado na criação
    pelo sistema anterior: não reserva de novo."""
    if pedidos is None:
        pedidos = store.listar_pedidos()
    reservado = {}
    for pedido in pedidos:
        if not _pedido_aguardando_pagamento(pedido):
            continue
        if pedido.get("estoque_baixado") is not False:
            continue
        movimentos = pedido.get("estoque_movimentos") or [
            {"produto_id": i.get("produto_id"),
             "quantidade": i.get("quantidade") or 0}
            for i in pedido.get("itens") or []]
        for mov in movimentos:
            if mov.get("produto_id"):
                reservado[mov["produto_id"]] = (
                    reservado.get(mov["produto_id"], 0)
                    + int(mov.get("quantidade") or 0))
    return reservado


def _estoque_disponivel(produto, reservado=None):
    """Unidades livres para vender. None = sem controle de estoque."""
    p = _normalizar_produto_estoque(produto)
    if not p["controla_estoque"]:
        return None
    if reservado is None:
        reservado = _reservado_por_produto()
    return p["quantidade"] - reservado.get(p["id"], 0)


def _baixar_estoque_pedido(pedido):
    """Baixa uma vez só, quando a venda é paga. Muta as marcas no pedido;
    quem chama persiste o pedido."""
    if pedido.get("estoque_baixado") is not False:
        return False  # já baixou (ou pedido antigo, baixado na criação)
    movimentos = pedido.get("estoque_movimentos")
    if movimentos is None:
        movimentos = _movimentos_estoque_itens(pedido.get("itens") or [])
        pedido["estoque_movimentos"] = movimentos
    for mov in movimentos:
        produto = store.obter_produto(str(mov.get("produto_id") or ""))
        if produto and parse_bool(produto.get("controla_estoque"), True):
            store.ajustar_estoque(
                produto["id"],
                int(produto.get("quantidade") or 0)
                - int(mov.get("quantidade") or 0))
    pedido["estoque_baixado"] = True
    pedido["estoque_devolvido"] = False
    return True


def _devolver_estoque_pedido(pedido):
    """Cancelou antes de entregar: se já tinha baixado, devolve; se só
    estava reservado, a reserva some sozinha com o cancelamento."""
    if pedido.get("estoque_devolvido"):
        return False
    if pedido.get("estoque_baixado") is False:
        return False
    movimentos = pedido.get("estoque_movimentos")
    if movimentos is None:
        movimentos = _movimentos_estoque_itens(pedido.get("itens") or [])
        pedido["estoque_movimentos"] = movimentos
    for mov in movimentos:
        produto = store.obter_produto(str(mov.get("produto_id") or ""))
        if produto and parse_bool(produto.get("controla_estoque"), True):
            store.ajustar_estoque(
                produto["id"],
                int(produto.get("quantidade") or 0)
                + int(mov.get("quantidade") or 0))
    pedido["estoque_devolvido"] = True
    return True


def _confirmar_pagamento(pedido, confirmado_por):
    """Marca pago + baixa o estoque uma vez só. Idempotente."""
    if pedido.get("pagamento_status") == "aprovado":
        return pedido
    _baixar_estoque_pedido(pedido)
    pagamento = dict(pedido.get("pagamento") or {})
    pagamento["status"] = "confirmado"
    pagamento["confirmado_em"] = agora_iso()
    pagamento["confirmado_por"] = confirmado_por
    atualizado = store.atualizar_pedido(pedido["id"], {
        "pagamento_status": "aprovado",
        "pagamento": pagamento,
        "estoque_baixado": pedido.get("estoque_baixado", True),
        "estoque_devolvido": pedido.get("estoque_devolvido", False),
        "estoque_movimentos": pedido.get("estoque_movimentos"),
    })
    return atualizado or pedido


def _selo_pagamento(pedido):
    """AGUARDANDO PIX / PAGO / aguardando pagamento no caixa etc."""
    forma = (pedido.get("pagamento") or {}).get("forma")
    if pedido.get("status") == "cancelado":
        return "CANCELADO"
    if pedido.get("pagamento_status") == "aprovado":
        return "PAGO"
    if forma == "pix_direto":
        return "AGUARDANDO PIX"
    if forma == "mercadopago":
        return "AGUARDANDO PAGAMENTO ONLINE"
    return "AGUARDANDO PAGAMENTO NO CAIXA"


def _visao_estoque(produto, reservado=None):
    base = _normalizar_produto_estoque(produto)
    p = {k: v for k, v in base.items() if k != "imagem_base64"}
    p.setdefault("descricao", "")
    p["custo"] = round(parse_valor(p.get("custo")), 2)
    p.setdefault("ativo", True)
    p["maioridade"] = parse_bool(p.get("maioridade"), False)
    p["imagem_url"] = (_imagem_url(produto) or _imagem_padrao(produto)
                       or "/static/img/capa.jpg")
    p["tem_imagem"] = bool(produto.get("imagem_base64"))
    disponivel = _estoque_disponivel(base, reservado)
    p["estoque_disponivel"] = disponivel
    p["reservado"] = (int(p.get("quantidade") or 0) - disponivel
                      if disponivel is not None else 0)
    p["esgotado"] = bool(disponivel is not None and disponivel <= 0)
    p["estoque_baixo"] = bool(
        p.get("controla_estoque", True) and not p["esgotado"]
        and disponivel is not None
        and disponivel <= int(p.get("estoque_minimo") or 0))
    p["caixas_aproximadas"] = (
        round(int(p.get("quantidade") or 0) / p["unidades_por_caixa"], 1)
        if p["unidades_por_caixa"] > 1 else None)
    p["composicao_texto"] = "; ".join(
        f"{i['nome']} x{i['quantidade']}" for i in p.get("composicao") or []
        if i.get("nome"))
    p["calculos"] = _calculos(produto)
    return p


def _visao_publica(produto, reservado=None):
    base = _normalizar_produto_estoque(produto)
    qtd = int(base.get("quantidade") or 0)
    controla = base["controla_estoque"]
    disponivel = _estoque_disponivel(base, reservado)
    return {
        "id": produto["id"],
        "nome": produto.get("nome") or "",
        "categoria": produto.get("categoria") or "Geral",
        "descricao": produto.get("descricao") or "",
        "preco": round(parse_valor(produto.get("preco")), 2),
        "quantidade": qtd,
        "estoque_disponivel": disponivel,
        "controla_estoque": controla,
        "esgotado": bool(disponivel is not None and disponivel <= 0),
        "ultimas_unidades": bool(
            disponivel is not None and 0 < disponivel
            <= int(base.get("estoque_minimo") or 0)),
        "ativo": parse_bool(produto.get("ativo"), True),
        "maioridade": parse_bool(produto.get("maioridade"), False),
        # None = sem foto cadastrada: o cardápio mantém a foto que já tem
        # (itens antigos) ou usa a imagem padrão (produto novo).
        "imagem_url": _imagem_url(produto) or _imagem_padrao(produto),
    }


def _dados_produto():
    if request.files or request.form:
        campos = ("nome", "codigo", "ean", "categoria", "descricao", "ncm",
                   "preco", "custo",
                   "quantidade", "estoque_minimo", "estoque_meta",
                   "fornecedor", "fornecedor_whatsapp",
                   "unidades_por_caixa", "embalagem", "composicao",
                   "controla_estoque", "ativo", "maioridade")
        return {k: request.form.get(k) for k in campos
                if request.form.get(k) is not None}
    return request.get_json(silent=True) or {}


@app.route("/api/produtos", methods=["GET"])
def api_listar_produtos():
    reservado = _reservado_por_produto()
    produtos = [_visao_estoque(p, reservado)
                for p in store.listar_produtos()]
    resumo = {
        "total_investido": round(sum(p["calculos"]["valor_estoque_custo"]
                                      for p in produtos), 2),
        "valor_total_venda": round(sum(p["calculos"]["valor_estoque_venda"]
                                        for p in produtos), 2),
        "lucro_potencial_total": round(sum(p["calculos"]["lucro_potencial"]
                                            for p in produtos), 2),
    }
    return jsonify({"ok": True, "modo": store.modo,
                    "produtos": produtos, "resumo": resumo,
                    "presets": PRESETS_EMBALAGEM})


@app.route("/api/cardapio/produtos", methods=["GET"])
def api_cardapio_produtos():
    """Produtos para o cardápio do cliente (sem custo/lucro)."""
    reservado = _reservado_por_produto()
    return jsonify({"ok": True, "produtos": [
        _visao_publica(p, reservado) for p in store.listar_produtos()]})


@app.route("/api/produtos", methods=["POST"])
def api_criar_produto():
    dados = _dados_produto()
    if not (dados.get("nome") or "").strip():
        return erro("Informe o nome do produto.")
    if store.produto_por_nome(dados["nome"]):
        return erro("Já existe um produto com esse nome no estoque. "
                    "Edite o existente para atualizar preço, foto e custo.", 409)
    try:
        imagem_base64, imagem_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    if imagem_base64:
        dados["imagem_base64"] = imagem_base64
        dados["imagem_tipo"] = imagem_tipo
    if "composicao" in dados:
        dados["composicao"] = _normalizar_composicao(dados.get("composicao"))
    try:
        produto = store.criar_produto(dados)
    except ValueError as exc:
        return erro(str(exc) if "NCM" in str(exc)
                    else "Preço/custo/quantidade inválidos.")
    except TypeError:
        return erro("Preço/custo/quantidade inválidos.")
    return jsonify({"ok": True, "produto": _visao_estoque(produto)}), 201


@app.route("/api/produtos/<produto_id>", methods=["PUT", "PATCH"])
def api_editar_produto(produto_id):
    if not store.obter_produto(produto_id):
        return erro("Produto não encontrado.", 404)
    dados = _dados_produto()
    outro = store.produto_por_nome(dados.get("nome") or "")
    if outro and outro["id"] != produto_id:
        return erro("Já existe outro produto com esse nome no estoque.", 409)
    try:
        imagem_base64, imagem_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    if imagem_base64:
        dados["imagem_base64"] = imagem_base64
        dados["imagem_tipo"] = imagem_tipo
    if "composicao" in dados:
        dados["composicao"] = _normalizar_composicao(dados.get("composicao"))
    try:
        produto = store.atualizar_produto(produto_id, dados)
    except ValueError as exc:
        return erro(str(exc) if "NCM" in str(exc)
                    else "Preço/custo/quantidade inválidos.")
    except TypeError:
        return erro("Preço/custo/quantidade inválidos.")
    return jsonify({"ok": True, "produto": _visao_estoque(produto)})


@app.route("/api/produtos/<produto_id>/imagem", methods=["GET", "POST", "PUT"])
def api_imagem_produto(produto_id):
    produto = store.obter_produto(produto_id)
    if not produto:
        return erro("Produto não encontrado.", 404)
    if request.method in ("POST", "PUT"):
        try:
            imagem_base64, imagem_tipo = _ler_foto_enviada()
        except ValueError as exc:
            return erro(str(exc))
        if not imagem_base64:
            return erro("Envie a imagem do produto (jpg, png ou webp).")
        atualizado = store.atualizar_produto(produto_id, {
            "imagem_base64": imagem_base64, "imagem_tipo": imagem_tipo})
        return jsonify({"ok": True, "produto": _visao_estoque(atualizado)})
    if not produto.get("imagem_base64"):
        return redirect("/static/img/capa.jpg")
    return Response(base64.b64decode(produto["imagem_base64"]),
                    mimetype=produto.get("imagem_tipo") or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.route("/api/produtos/<produto_id>", methods=["DELETE"])
def api_excluir_produto(produto_id):
    if not store.excluir_produto(produto_id):
        return erro("Produto não encontrado.", 404)
    return jsonify({"ok": True})


@app.route("/api/produtos/<produto_id>/estoque", methods=["POST"])
def api_ajustar_estoque(produto_id):
    """Entrada/saída/ajuste em unidades ou por caixa/fardo/engradado.

    {"acao": "entrada_caixa", "caixas": 2, "unidades_por_caixa": 24}
    {"acao": "entrada"|"saida"|"ajuste", "quantidade": 10}
    Aceita também o formato do Bar do Zé: {"tipo": "caixa"|"unidades"|"ajuste"}.
    """
    produto = store.obter_produto(produto_id)
    if not produto:
        return erro("Produto não encontrado.", 404)
    produto = _normalizar_produto_estoque(produto)
    dados = request.get_json(silent=True) or {}
    acao = (dados.get("acao") or dados.get("tipo") or "").lower()
    acao = {"caixa": "entrada_caixa", "unidades": "unidades"}.get(acao, acao)
    # unidades por caixa / embalagem podem ser ajustados na entrada
    campos_extra = {}
    if dados.get("unidades_por_caixa") is not None:
        try:
            produto["unidades_por_caixa"] = max(
                1, int(dados["unidades_por_caixa"]))
        except (TypeError, ValueError):
            return erro("Unidades por caixa inválidas.")
        campos_extra["unidades_por_caixa"] = produto["unidades_por_caixa"]
    if dados.get("embalagem"):
        produto["embalagem"] = str(dados["embalagem"])
        campos_extra["embalagem"] = produto["embalagem"]
    antes = int(produto.get("quantidade") or 0)
    if acao == "entrada_caixa":
        try:
            caixas = int(dados.get("caixas", dados.get("quantidade")))
        except (TypeError, ValueError):
            return erro("Informe quantas caixas entraram (1, 2, 3...).")
        if caixas <= 0:
            return erro("Informe quantas caixas entraram (1, 2, 3...).")
        somadas = caixas * produto["unidades_por_caixa"]
        nova = antes + somadas
        movimento = (f"entraram {caixas} caixa(s) de "
                     f"{produto['unidades_por_caixa']} = +{somadas} unidades")
    elif acao in ("entrada", "saida", "ajuste", "unidades"):
        try:
            qtd = int(dados.get("quantidade"))
        except (TypeError, ValueError):
            return erro("Informe a quantidade (número inteiro).")
        if acao == "entrada":
            if qtd <= 0:
                return erro("Informe quantas unidades entraram.")
            nova = antes + qtd
            movimento = f"+{qtd} unidade(s)"
        elif acao == "saida":
            if qtd <= 0:
                return erro("Informe quantas unidades saíram.")
            nova = antes - qtd
            movimento = f"-{qtd} unidade(s)"
        elif acao == "unidades":
            if qtd == 0:
                return erro("Informe quantas unidades entraram ou saíram.")
            nova = antes + qtd
            movimento = f"{qtd:+d} unidade(s)"
        else:
            nova = qtd
            movimento = f"contagem ajustada para {qtd} unidades"
    else:
        return erro("Ação inválida: use entrada_caixa, entrada, saida "
                    "ou ajuste.")
    if nova < 0:
        return erro(f"Estoque não pode ficar negativo: {produto['nome']} tem "
                    f"{antes} unidade(s).", 409)
    campos_extra.update({"quantidade": nova, "controla_estoque": True})
    atualizado = store.atualizar_produto(produto_id, campos_extra)
    return jsonify({"ok": True, "produto": _visao_estoque(atualizado),
                    "antes": antes, "movimento": movimento,
                    "mensagem": f"{produto['nome']}: {movimento}. "
                                f"Estoque agora: {nova} unidades."})



# --------------------------------------------------------------------------
# Lista de compra pro fornecedor: o que zerou/baixou, em caixas
# --------------------------------------------------------------------------
def _meta_estoque(produto):
    """Meta = até onde abastecer. Editável (estoque_meta); 0/automática
    = estoque mínimo + 1 caixa."""
    p = _normalizar_produto_estoque(produto)
    if p["estoque_meta"] > p["estoque_minimo"]:
        return p["estoque_meta"]
    return p["estoque_minimo"] + p["unidades_por_caixa"]


def _item_lista_compra(produto, reservado):
    p = _normalizar_produto_estoque(produto)
    if not p["controla_estoque"] or not parse_bool(p.get("ativo"), True):
        return None
    disponivel = _estoque_disponivel(p, reservado)
    if disponivel is None or disponivel > p["estoque_minimo"]:
        return None
    meta = _meta_estoque(p)
    falta = max(1, meta - disponivel)
    caixas = math.ceil(falta / p["unidades_por_caixa"])
    return {
        "produto_id": p["id"], "nome": p["nome"],
        "categoria": p.get("categoria") or "",
        "imagem_url": _imagem_url(produto) or _imagem_padrao(produto),
        "embalagem": p["embalagem"],
        "estoque": p["quantidade"], "estoque_disponivel": disponivel,
        "estoque_minimo": p["estoque_minimo"], "estoque_meta": meta,
        "meta_automatica": not (p["estoque_meta"] > p["estoque_minimo"]),
        "falta_unidades": falta,
        "unidades_por_caixa": p["unidades_por_caixa"],
        "caixas_sugeridas": caixas,
        "unidades_sugeridas": caixas * p["unidades_por_caixa"],
        "situacao": "zerado" if disponivel <= 0 else "baixo",
        "fornecedor": p["fornecedor"],
        "fornecedor_whatsapp": p["fornecedor_whatsapp"],
    }


def _link_whatsapp(numero, texto):
    digitos = re.sub(r"\D", "", str(numero or ""))
    if len(digitos) in (10, 11):
        digitos = "55" + digitos
    if len(digitos) not in (12, 13):
        return ""
    return ("https://wa.me/" + digitos + "?text="
            + urllib.parse.quote(texto))


def _texto_lista_compra(grupo):
    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y")
    linhas = [f"🛒 Lista de compra — Adega ({hoje})",
              f"Fornecedor: {grupo['fornecedor']}", ""]
    for item in grupo["itens"]:
        linhas.append(
            f"• {item['caixas_sugeridas']} caixa(s) de {item['nome']} "
            f"({item['unidades_por_caixa']} un. por caixa = "
            f"{item['unidades_sugeridas']} un.)")
    linhas += ["", "Pode separar pra mim, por favor? Obrigado!"]
    return "\n".join(linhas)


def gerar_lista_compra(fornecedor_filtro=None):
    reservado = _reservado_por_produto()
    grupos = {}
    for produto in store.listar_produtos():
        item = _item_lista_compra(produto, reservado)
        if not item:
            continue
        nome_forn = item["fornecedor"] or "Sem fornecedor"
        chave = _sem_acento_norm(nome_forn)
        if fornecedor_filtro and chave != _sem_acento_norm(fornecedor_filtro):
            continue
        grupo = grupos.setdefault(chave, {
            "fornecedor": nome_forn, "chave": chave,
            "whatsapp": "", "itens": []})
        if not grupo["whatsapp"] and item["fornecedor_whatsapp"]:
            grupo["whatsapp"] = item["fornecedor_whatsapp"]
        grupo["itens"].append(item)
    lista_grupos = sorted(grupos.values(),
                          key=lambda g: (g["fornecedor"] == "Sem fornecedor",
                                         g["fornecedor"].lower()))
    for grupo in lista_grupos:
        grupo["itens"].sort(key=lambda i: (i["categoria"], i["nome"].lower()))
        grupo["total_caixas"] = sum(i["caixas_sugeridas"]
                                    for i in grupo["itens"])
        grupo["total_unidades"] = sum(i["unidades_sugeridas"]
                                      for i in grupo["itens"])
        grupo["texto"] = _texto_lista_compra(grupo)
        grupo["whatsapp_link"] = _link_whatsapp(grupo["whatsapp"],
                                                grupo["texto"])
    return {
        "nome_loja": "Adega",
        "data": datetime.now(ZoneInfo("America/Sao_Paulo"))
                .strftime("%d/%m/%Y"),
        "grupos": lista_grupos,
        "total_itens": sum(len(g["itens"]) for g in lista_grupos),
        "total_caixas": sum(g["total_caixas"] for g in lista_grupos),
        "fornecedores": sorted({
            (_normalizar_produto_estoque(p)["fornecedor"]
             or "Sem fornecedor")
            for p in store.listar_produtos()
            if _normalizar_produto_estoque(p)["controla_estoque"]}),
    }


@app.route("/api/lista-compra")
def api_lista_compra():
    return jsonify({"ok": True,
                    **gerar_lista_compra(request.args.get("fornecedor"))})


@app.route("/caixa/lista-compra")
def tela_lista_compra_imprimir():
    lista = gerar_lista_compra(request.args.get("fornecedor"))
    return render_template("lista_compra.html", lista=lista)


@app.route("/caixa/lista-compra.txt")
def lista_compra_texto():
    lista = gerar_lista_compra(request.args.get("fornecedor"))
    if lista["grupos"]:
        texto = "\n\n".join(g["texto"] for g in lista["grupos"])
    else:
        texto = (f"Lista de compra — Adega ({lista['data']})\n\n"
                 "Nada pra comprar agora. Estoque acima do mínimo. 🍺")
    return Response(texto + "\n", mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             'attachment; filename="lista-de-compra.txt"'})


@app.route("/caixa/lista-compra.pdf")
def lista_compra_pdf():
    lista = gerar_lista_compra(request.args.get("fornecedor"))
    linhas = [f"Lista de compra - Adega ({lista['data']})", ""]
    if not lista["grupos"]:
        linhas.append("Nada pra comprar agora. Estoque acima do minimo.")
    for grupo in lista["grupos"]:
        linhas.append(f"Fornecedor: {grupo['fornecedor']}"
                      + (f" - WhatsApp {grupo['whatsapp']}"
                         if grupo["whatsapp"] else ""))
        for item in grupo["itens"]:
            linhas.append(
                f"- {item['caixas_sugeridas']} caixa(s) de {item['nome']} "
                f"({item['unidades_por_caixa']} un. por caixa = "
                f"{item['unidades_sugeridas']} un.) - tem "
                f"{item['estoque_disponivel']}, meta {item['estoque_meta']}")
        linhas.append(f"  Total: {grupo['total_caixas']} caixa(s), "
                      f"{grupo['total_unidades']} unidades")
        linhas.append("")
    return Response(gerar_pdf_texto(linhas), mimetype="application/pdf",
                    headers={"Content-Disposition":
                             'attachment; filename="lista-de-compra.pdf"'})


@app.route("/api/lista-compra/entrada", methods=["POST"])
def api_lista_compra_entrada():
    """Chegou a compra: dá entrada em caixas de vários itens de uma vez.
    A chave de idempotência impede duplicar se apertar duas vezes."""
    dados = request.get_json(silent=True) or {}
    chave = str(dados.get("chave_idempotencia") or "").strip()
    if len(chave) < 8:
        return erro("Faltou a chave da entrada. Gere a lista de novo.")
    itens = dados.get("itens") or []
    if not itens:
        return erro("Nenhum item na lista pra dar entrada.")
    planejados = []
    for item in itens:
        produto = store.obter_produto(str(item.get("produto_id") or ""))
        if not produto:
            return erro("Um produto da lista não existe mais. "
                        "Gere a lista de novo.", 404)
        produto = _normalizar_produto_estoque(produto)
        try:
            caixas = int(item.get("caixas"))
        except (TypeError, ValueError):
            return erro(f"Caixas inválidas para {produto['nome']}.")
        if caixas < 0 or caixas > 999:
            return erro(f"Caixas inválidas para {produto['nome']}.")
        if caixas:
            planejados.append((produto, caixas))
    if not planejados:
        return erro("Informe pelo menos 1 caixa em algum item.")
    registro = {"criado_em": agora_iso(),
                "itens": [{"produto_id": p["id"], "nome": p["nome"],
                           "caixas": c,
                           "unidades": c * p["unidades_por_caixa"]}
                          for p, c in planejados]}
    if not store.registrar_compra_estoque(chave, registro):
        return jsonify({"ok": True, "ja_processado": True,
                        "mensagem": "Essa entrada já tinha sido feita. "
                                    "Não somei de novo.",
                        "lista": gerar_lista_compra()})
    atualizados = []
    for produto, caixas in planejados:
        nova = int(produto.get("quantidade") or 0) \
            + caixas * produto["unidades_por_caixa"]
        store.atualizar_produto(produto["id"], {
            "quantidade": nova, "controla_estoque": True,
            "unidades_por_caixa": produto["unidades_por_caixa"],
            "embalagem": produto["embalagem"]})
        atualizados.append({"produto_id": produto["id"],
                            "nome": produto["nome"], "caixas": caixas,
                            "unidades": caixas * produto["unidades_por_caixa"],
                            "estoque_agora": nova})
    total_unidades = sum(a["unidades"] for a in atualizados)
    return jsonify({"ok": True, "ja_processado": False,
                    "atualizados": atualizados,
                    "mensagem": f"✅ Entrada feita: {len(atualizados)} "
                                f"produto(s), {total_unidades} unidades "
                                "somadas no estoque.",
                    "lista": gerar_lista_compra()})



# --------------------------------------------------------------------------
# Nota fiscal de entrada (XML da NF-e ou PDF do DANFE) -> estoque
# Fluxo: analisar (lê e sugere casamento, NÃO grava nada) -> tela de
# conferência editável -> confirmar (soma no estoque, atualiza custo,
# registra a compra com o arquivo guardado em base64 no banco, igual à
# foto do produto). Mesma nota/chave não entra duas vezes sem aviso e
# confirmação explícita. Só o dono logado (before_request protege
# /api/nota-entrada*). Sem serviço externo e sem credencial nova.
# --------------------------------------------------------------------------
NOTA_TAMANHO_MAX = 8 * 1024 * 1024


def _nota_numero(valor):
    """Número da nota: '1.234,56', '1234.56', 12 -> float (0 se inválido)."""
    try:
        return parse_valor(valor)
    except (TypeError, ValueError):
        return 0.0


def _nota_ean(valor):
    digitos = re.sub(r"\D", "", str(valor or ""))
    # "SEM GTIN" e códigos curtos não são EAN
    return digitos if len(digitos) in (8, 12, 13, 14) else ""


def _categoria_sugerida_nota(nome):
    n = _sem_acento_norm(nome)
    if "copao" in n:
        return "Copão"
    if "cerveja" in n:
        return "Cervejas"
    if "vinho" in n or "espumante" in n:
        return "Vinhos"
    if any(t in n for t in ("vodka", "vodca", "whisky", "whiskey",
                            "cachaca", "rum ", "destilado")) \
            or re.search(r"\bgin\b", n):
        return "Destilados"
    if "energetico" in n:
        return "Energéticos"
    if "gelo" in n:
        return "Gelo"
    if "cigarro" in n or "tabacaria" in n:
        return "Cigarros e Tabacaria"
    if "refrigerante" in n or re.search(r"\brefri\b", n) \
            or "tonica" in n or "suco" in n:
        return "Refrigerantes e Sucos"
    if "agua" in n:
        return "Águas"
    return "Geral"


def _maioridade_sugerida_nota(nome, categoria=""):
    n = _sem_acento_norm(nome)
    c = _sem_acento_norm(categoria)
    if "sem alcool" in n or "zero alcool" in n:
        return False
    if c in ("copao", "cervejas", "vinhos", "destilados",
             "cigarros e tabacaria"):
        return True
    return bool(any(t in n for t in (
        "cerveja", "vinho", "espumante", "vodka", "vodca", "whisky",
        "whiskey", "cachaca", "cigarro", "tabacaria", "licor", "copao"))
        or re.search(r"\bgin\b", n))


def _item_nota(nome, codigo="", ean="", ncm="", unidade="",
               quantidade=0, valor_unitario=0, valor_total=0):
    qtd = _nota_numero(quantidade)
    vun = round(_nota_numero(valor_unitario), 4)
    vtot = round(_nota_numero(valor_total), 2)
    if not vtot and qtd and vun:
        vtot = round(qtd * vun, 2)
    if not vun and qtd and vtot:
        vun = round(vtot / qtd, 4)
    try:
        ncm_fmt = _validar_ncm(ncm)
    except ValueError:
        ncm_fmt = ""
    nome = re.sub(r"\s+", " ", str(nome or "")).strip()[:120]
    categoria = _categoria_sugerida_nota(nome)
    return {
        "nome": nome,
        "codigo": str(codigo or "").strip()[:40],
        "ean": _nota_ean(ean),
        "ncm": ncm_fmt,
        "unidade": str(unidade or "").strip().upper()[:10],
        "quantidade_nota": qtd,
        # quantidade que entra no estoque (unidades): editável na
        # conferência — se a nota veio em caixa, o dono ajusta aqui
        "quantidade": max(0, int(round(qtd))),
        "custo_unitario": round(vun, 2),
        "valor_total": vtot,
        "categoria_sugerida": categoria,
        "maioridade_sugerida": _maioridade_sugerida_nota(nome, categoria),
    }


def _avisos_itens_nota(itens):
    avisos = []
    for item in itens:
        un = (item.get("unidade") or "").upper()
        if un in ("CX", "FD", "FARDO", "CAIXA", "PCT", "PC", "ENG"):
            avisos.append(
                f"“{item['nome']}” veio em {un} na nota: confira na "
                "conferência quantas UNIDADES entram no estoque e o "
                "custo por unidade (não por caixa).")
        qtd = item.get("quantidade_nota") or 0
        if qtd and abs(qtd - round(qtd)) > 0.001:
            avisos.append(
                f"“{item['nome']}” tem quantidade fracionada na nota "
                f"({qtd}): a quantidade do estoque foi arredondada — "
                "confira na conferência.")
    return avisos


# ---- XML da NF-e ----
def _xml_local(tag):
    return str(tag).rsplit("}", 1)[-1]


def _xml_filho(elemento, nome):
    if elemento is None:
        return None
    for filho in elemento:
        if _xml_local(filho.tag) == nome:
            return filho
    return None


def _xml_texto(elemento, nome):
    filho = _xml_filho(elemento, nome)
    return (filho.text or "").strip() if filho is not None else ""


def _xml_buscar(elemento, nome):
    if elemento is None:
        return None
    for no in elemento.iter():
        if _xml_local(no.tag) == nome:
            return no
    return None


def _parse_xml_nfe(bruto):
    try:
        raiz = ET.fromstring(bruto)
    except ET.ParseError:
        raise ValueError(
            "Arquivo XML inválido: não consegui ler. Envie o XML da "
            "NF-e do fornecedor (ou o PDF do DANFE).")
    inf = _xml_buscar(raiz, "infNFe")
    if inf is None:
        raise ValueError(
            "Esse XML não parece ser de NF-e (não achei os dados da "
            "nota). Envie o XML da NF-e do fornecedor ou o PDF do DANFE.")
    chave = re.sub(r"\D", "", inf.get("Id") or "")
    if len(chave) != 44:
        ch = _xml_buscar(raiz, "chNFe")
        chave = re.sub(r"\D", "", ch.text or "") if ch is not None else ""
    ide = _xml_filho(inf, "ide")
    emit = _xml_filho(inf, "emit")
    total_el = _xml_buscar(_xml_filho(inf, "total"), "ICMSTot")
    data = _xml_texto(ide, "dhEmi") or _xml_texto(ide, "dEmi")
    itens = []
    for det in inf:
        if _xml_local(det.tag) != "det":
            continue
        prod = _xml_filho(det, "prod")
        if prod is None:
            continue
        nome = _xml_texto(prod, "xProd")
        if not nome:
            continue
        itens.append(_item_nota(
            nome,
            codigo=_xml_texto(prod, "cProd"),
            ean=_xml_texto(prod, "cEAN") or _xml_texto(prod, "cEANTrib"),
            ncm=_xml_texto(prod, "NCM"),
            unidade=_xml_texto(prod, "uCom") or _xml_texto(prod, "uTrib"),
            quantidade=_xml_texto(prod, "qCom") or _xml_texto(prod, "qTrib"),
            valor_unitario=(_xml_texto(prod, "vUnCom")
                            or _xml_texto(prod, "vUnTrib")),
            valor_total=_xml_texto(prod, "vProd"),
        ))
    if not itens:
        raise ValueError(
            "Li o XML, mas não achei nenhum item/produto na nota. "
            "Confira se é o XML completo da NF-e de compra.")
    avisos = []
    prot = _xml_buscar(raiz, "infProt")
    cstat = _xml_texto(prot, "cStat") if prot is not None else ""
    if cstat and cstat not in ("100", "150"):
        avisos.append(
            f"Atenção: o protocolo dessa NF-e está com status {cstat} "
            "(diferente de autorizada). Confira com o fornecedor se a "
            "nota vale antes de dar entrada.")
    modelo = _xml_texto(ide, "mod")
    if modelo and modelo != "55":
        avisos.append(
            f"Essa nota é modelo {modelo} (NF-e de compra é modelo 55). "
            "Confira se é a nota certa antes de confirmar.")
    avisos += _avisos_itens_nota(itens)
    return {
        "fonte": "xml",
        "precisa_conferencia": False,
        "fornecedor": _xml_texto(emit, "xNome"),
        "fornecedor_cnpj": re.sub(
            r"\D", "", _xml_texto(emit, "CNPJ") or _xml_texto(emit, "CPF")),
        "numero": _xml_texto(ide, "nNF"),
        "serie": _xml_texto(ide, "serie"),
        "chave": chave if len(chave) == 44 else "",
        "data_emissao": data[:10],
        "total": round(_nota_numero(_xml_texto(total_el, "vNF")), 2)
                 or round(sum(i["valor_total"] for i in itens), 2),
        "itens": itens,
        "avisos": avisos,
    }


# ---- PDF do DANFE (texto embutido; foto/scan não lê) ----
def _pdf_decodificar_literal(texto):
    saida = bytearray()
    i = 0
    while i < len(texto):
        c = texto[i]
        if c == "\\" and i + 1 < len(texto):
            prox = texto[i + 1]
            mapa = {"n": "\n", "r": "\r", "t": "\t", "b": "\b",
                    "f": "\f", "(": "(", ")": ")", "\\": "\\"}
            if prox in mapa:
                saida += mapa[prox].encode("latin-1", "replace")
                i += 2
                continue
            if prox.isdigit():
                octal = texto[i + 1:i + 4]
                digitos = ""
                for d in octal:
                    if d in "01234567" and len(digitos) < 3:
                        digitos += d
                    else:
                        break
                saida.append(int(digitos, 8) & 0xFF)
                i += 1 + len(digitos)
                continue
            i += 2
            continue
        saida += c.encode("latin-1", "replace")
        i += 1
    bruto = bytes(saida)
    for cod in ("utf-8", "latin-1"):
        try:
            return bruto.decode(cod)
        except UnicodeDecodeError:
            continue
    return bruto.decode("latin-1", "replace")


def _pdf_decodificar_hex(hextexto):
    hextexto = re.sub(r"\s+", "", hextexto)
    if len(hextexto) % 2:
        hextexto += "0"
    try:
        bruto = bytes.fromhex(hextexto)
    except ValueError:
        return ""
    if bruto.startswith(b"\xfe\xff") or bruto.count(b"\x00") > len(bruto) // 4:
        try:
            return bruto.decode("utf-16-be").lstrip("\ufeff")
        except UnicodeDecodeError:
            pass
    for cod in ("utf-8", "latin-1"):
        try:
            return bruto.decode(cod)
        except UnicodeDecodeError:
            continue
    return bruto.decode("latin-1", "replace")


def _pdf_extrair_texto(bruto):
    """Texto embutido do PDF (streams FlateDecode, operadores Tj/TJ).
    Sem pacote extra. PDF de foto/scan não tem texto: volta vazio."""
    partes = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", bruto, re.S):
        dados = m.group(1).rstrip(b"\r\n")
        try:
            conteudo = zlib.decompress(dados)
        except Exception:
            conteudo = dados
        if b"Tj" not in conteudo and b"TJ" not in conteudo:
            continue
        texto = conteudo.decode("latin-1", "replace")
        pilha = []       # strings aguardando operador
        em_array = False
        array = []
        for tok in re.finditer(
                r"\((?:\\.|[^\\()])*\)|<([0-9A-Fa-f\s]+)>|(\[|\])"
                r"|([A-Za-z'\"]+)|(-?\d+\.?\d*)", texto):
            trecho = tok.group(0)
            if trecho.startswith("("):
                valor = _pdf_decodificar_literal(trecho[1:-1])
                (array if em_array else pilha).append(valor)
            elif tok.group(1) is not None:
                valor = _pdf_decodificar_hex(tok.group(1))
                (array if em_array else pilha).append(valor)
            elif trecho == "[":
                em_array, array = True, []
            elif trecho == "]":
                em_array = False
                pilha.append("".join(array))
                array = []
            elif tok.group(3):
                op = tok.group(3)
                if op in ("Tj", "TJ", "'", '"'):
                    if pilha:
                        partes.append(pilha[-1])
                        partes.append(" ")
                    pilha = []
                elif op in ("Td", "TD", "T", "ET"):
                    partes.append("\n")
                    pilha = []
    texto = "".join(partes)
    texto = re.sub(r"[ \t]+", " ", texto)
    texto = re.sub(r"\n\s*\n+", "\n", texto)
    return texto.strip()


_RE_ITEM_PDF = re.compile(
    r"(?P<desc>[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9 .,\-/xX]{2,90}?)\s+"
    r"(?P<ncm>\d{4}\.?\d{2}\.?\d{2})\s+"
    r"(?:\d{3}\s+)?(?:\d{4}\s+)?"
    r"(?P<un>UN|CX|PC|LT|KG|FD|PT|GF|PCT|ENG|ML|L)\s+"
    r"(?P<qtd>[\d.]+,\d+|\d+)\s+"
    r"(?P<vun>[\d.]+,\d+)\s+"
    r"(?P<vtot>[\d.]+,\d{2})\b",
    re.IGNORECASE)


def _itens_pdf(texto):
    itens, vistos = [], set()
    # linha a linha primeiro; depois o texto corrido (DANFE monta a
    # tabela em pedaços posicionados, nem sempre em linhas)
    candidatos = []
    for linha in texto.splitlines():
        candidatos += list(_RE_ITEM_PDF.finditer(linha))
    if not candidatos:
        candidatos = list(_RE_ITEM_PDF.finditer(
            re.sub(r"\s+", " ", texto)))
    for m in candidatos:
        desc = re.sub(r"\s+", " ", m.group("desc")).strip(" -|")
        # tira código numérico/EAN colado no começo da descrição
        desc = re.sub(r"^\d{1,14}\s+", "", desc).strip()
        if len(desc) < 3 or not re.search(r"[A-Za-zÀ-ÿ]{3}", desc):
            continue
        if _sem_acento_norm(desc) in (
                "descricao do produto servico", "dados do produto"):
            continue
        item = _item_nota(desc, ncm=m.group("ncm"),
                          unidade=m.group("un"),
                          quantidade=m.group("qtd"),
                          valor_unitario=m.group("vun"),
                          valor_total=m.group("vtot"))
        if item["quantidade_nota"] <= 0 or item["valor_total"] <= 0:
            continue
        chave_item = (_sem_acento_norm(item["nome"]), item["ncm"],
                      item["quantidade_nota"], item["valor_total"])
        if chave_item in vistos:
            continue
        vistos.add(chave_item)
        itens.append(item)
    return itens


def _parse_pdf_danfe(bruto):
    texto = _pdf_extrair_texto(bruto)
    if len(re.sub(r"\s", "", texto)) < 40:
        raise ValueError(
            "Não consegui ler texto desse PDF (parece foto/scan ou PDF "
            "protegido). Envie o XML da NF-e ou o PDF do DANFE gerado "
            "pelo sistema do fornecedor, com texto selecionável.")
    corrido = re.sub(r"\s+", " ", texto)
    chave = ""
    m = re.search(r"(?:\d{4}[\s.]?){10}\d{4}", corrido)
    if m:
        digitos = re.sub(r"\D", "", m.group(0))
        if len(digitos) == 44:
            chave = digitos
    if not chave:
        m = re.search(r"\b\d{44}\b", corrido)
        chave = m.group(0) if m else ""
    numero = ""
    m = re.search(r"(?:NF-?e|NOTA FISCAL)[^0-9]{0,40}N[ºo°.]?\s*"
                  r"([\d.]{1,12})", corrido, re.IGNORECASE)
    if not m:
        m = re.search(r"N[ºo°]\s*([\d.]{1,12})\s*(?:S[ÉE]RIE|SERIE)",
                      corrido, re.IGNORECASE)
    if m:
        numero = re.sub(r"\D", "", m.group(1)).lstrip("0") or m.group(1)
    serie = ""
    m = re.search(r"S[ÉE]RIE\s*[:.]?\s*(\d{1,3})", corrido, re.IGNORECASE)
    if m:
        serie = m.group(1)
    data = ""
    m = re.search(r"(?:DATA DE EMISS[ÃA]O|EMISS[ÃA]O)[^0-9]{0,20}"
                  r"(\d{2}/\d{2}/\d{4})", corrido, re.IGNORECASE)
    if not m:
        m = re.search(r"\b(\d{2}/\d{2}/\d{4})\b", corrido)
    if m:
        d, mes, ano = m.group(1).split("/")
        data = f"{ano}-{mes}-{d}"
    fornecedor = ""
    m = re.search(r"RECEBEMOS DE\s+(.+?)\s+OS PRODUTOS", corrido,
                  re.IGNORECASE)
    if m:
        fornecedor = m.group(1).strip(" -")[:80]
    cnpj = ""
    m = re.search(r"\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}", corrido)
    if m:
        cnpj = re.sub(r"\D", "", m.group(0))
    total = 0.0
    m = re.search(r"VALOR TOTAL DA NOTA[^0-9]{0,30}([\d.]+,\d{2})",
                  corrido, re.IGNORECASE)
    if m:
        total = round(_nota_numero(m.group(1)), 2)
    itens = _itens_pdf(texto)
    avisos = [
        "⚠️ Leitura de PDF (DANFE): confira TODOS os campos e itens "
        "na tela de conferência antes de confirmar — PDF pode vir com "
        "item cortado, trocado ou faltando. O XML da NF-e é mais "
        "confiável.",
    ]
    if not itens:
        avisos.append(
            "Não achei os itens automaticamente nesse PDF. Adicione "
            "os itens na mão na conferência (botão “Adicionar item”) "
            "ou envie o XML da NF-e.")
    if not fornecedor:
        avisos.append("Não achei o nome do fornecedor no PDF: "
                      "preencha na conferência.")
    avisos += _avisos_itens_nota(itens)
    return {
        "fonte": "pdf",
        "precisa_conferencia": True,
        "fornecedor": fornecedor,
        "fornecedor_cnpj": cnpj,
        "numero": numero,
        "serie": serie,
        "chave": chave,
        "data_emissao": data,
        "total": total or round(sum(i["valor_total"] for i in itens), 2),
        "itens": itens,
        "avisos": avisos,
    }


def _ler_arquivo_nota():
    """Arquivo da nota vindo em multipart (campo nota/arquivo) ou em
    JSON com arquivo_base64. Retorna (nome, tipo, bytes)."""
    arquivo = None
    if request.files:
        arquivo = (request.files.get("nota")
                   or request.files.get("arquivo")
                   or next(iter(request.files.values()), None))
    if arquivo is not None and arquivo.filename:
        bruto = arquivo.read()
        nome = os.path.basename(arquivo.filename)[:120]
    else:
        dados = request.get_json(silent=True) or {}
        texto = dados.get("arquivo_base64") or ""
        if "," in texto and texto.strip().startswith("data:"):
            texto = texto.split(",", 1)[1]
        if not texto:
            raise ValueError(
                "Envie o arquivo da nota: XML da NF-e ou PDF do DANFE.")
        try:
            bruto = base64.b64decode(texto, validate=True)
        except Exception:
            raise ValueError("Arquivo da nota inválido. Envie o XML "
                             "da NF-e ou o PDF do DANFE.")
        nome = os.path.basename(
            str(dados.get("arquivo_nome") or "nota"))[:120]
    if not bruto:
        raise ValueError("O arquivo da nota veio vazio. Envie o XML "
                         "da NF-e ou o PDF do DANFE.")
    if len(bruto) > NOTA_TAMANHO_MAX:
        raise ValueError("Arquivo da nota muito grande (máx. 8 MB).")
    if bruto[:5] == b"%PDF-":
        tipo = "application/pdf"
    elif bruto.lstrip()[:1] == b"<":
        tipo = "application/xml"
    else:
        raise ValueError(
            "Arquivo inválido: só aceito XML da NF-e ou PDF do DANFE. "
            "Foto/print da nota não lê.")
    return nome, tipo, bruto


def _identidade_nota(nota, sha256_arquivo):
    chave = re.sub(r"\D", "", str(nota.get("chave") or ""))
    if len(chave) == 44:
        return "chave:" + chave
    numero = re.sub(r"\D", "", str(nota.get("numero") or ""))
    cnpj = re.sub(r"\D", "", str(nota.get("fornecedor_cnpj") or ""))
    if numero and cnpj:
        serie = re.sub(r"\D", "", str(nota.get("serie") or ""))
        return f"numero:{cnpj}:{serie}:{numero}"
    return "arquivo:" + sha256_arquivo


def _casar_item_nota(item, produtos):
    """Sugere produto existente: EAN > código > nome igual > parecido."""
    ean = _nota_ean(item.get("ean"))
    if ean:
        for p in produtos:
            if _nota_ean(p.get("ean")) == ean:
                return p, "mesmo EAN/código de barras"
    codigo = str(item.get("codigo") or "").strip().lower()
    if codigo:
        for p in produtos:
            if str(p.get("codigo") or "").strip().lower() == codigo:
                return p, "mesmo código do fornecedor"
    nome_norm = _sem_acento_norm(item.get("nome"))
    for p in produtos:
        if _sem_acento_norm(p.get("nome")) == nome_norm:
            return p, "mesmo nome"
    melhor, melhor_nota = None, 0.0
    tokens_item = set(nome_norm.split())
    for p in produtos:
        nome_p = _sem_acento_norm(p.get("nome"))
        nota_sim = difflib.SequenceMatcher(None, nome_norm, nome_p).ratio()
        tokens_p = set(nome_p.split())
        if tokens_item and tokens_p:
            jaccard = len(tokens_item & tokens_p) / len(tokens_item | tokens_p)
            nota_sim = max(nota_sim, jaccard)
        if nota_sim > melhor_nota:
            melhor, melhor_nota = p, nota_sim
    if melhor is not None and melhor_nota >= 0.72:
        return melhor, "nome parecido — confira se é o mesmo produto"
    return None, ""


def _nota_publica(nota):
    """Registro da compra sem o arquivo em base64 (só metadados)."""
    if not nota:
        return None
    publica = {k: v for k, v in nota.items() if k != "arquivo_base64"}
    publica["tem_arquivo"] = bool(nota.get("arquivo_base64"))
    return publica


@app.errorhandler(413)
def _arquivo_muito_grande(_exc):
    return erro("Arquivo muito grande (máx. 8 MB). Para a nota, envie "
                "o XML da NF-e ou o PDF do DANFE.", 413)


@app.route("/api/nota-entrada/analisar", methods=["POST"])
def api_nota_entrada_analisar():
    """Lê XML/PDF e devolve a conferência. NÃO grava nada no estoque."""
    try:
        nome_arquivo, tipo, bruto = _ler_arquivo_nota()
        nota = (_parse_pdf_danfe(bruto) if tipo == "application/pdf"
                else _parse_xml_nfe(bruto))
    except ValueError as exc:
        return erro(str(exc))
    sha = hashlib.sha256(bruto).hexdigest()
    identidade = _identidade_nota(nota, sha)
    existente = store.buscar_nota_entrada(identidade)
    produtos = store.listar_produtos()
    for item in nota["itens"]:
        sugerido, motivo = _casar_item_nota(item, produtos)
        item["produto_sugerido_id"] = sugerido["id"] if sugerido else None
        item["produto_sugerido_nome"] = (sugerido.get("nome")
                                         if sugerido else None)
        item["casamento"] = motivo
        # preço de venda: o que já está no produto, ou vazio p/ novo.
        # Nunca inventa margem: quem decide o preço é o dono.
        item["preco_venda"] = (round(parse_valor(sugerido.get("preco")), 2)
                               if sugerido else None)
        item["tem_imagem"] = bool(sugerido and sugerido.get("imagem_base64"))
    nota["arquivo"] = {"nome": nome_arquivo, "tipo": tipo,
                       "tamanho": len(bruto), "sha256": sha}
    nota["duplicada"] = bool(existente)
    nota["nota_existente"] = _nota_publica(existente)
    if existente:
        nota["avisos"] = list(nota.get("avisos") or []) + [
            "⚠️ Essa nota já entrou no estoque antes"
            + (f" (registrada em {str(existente.get('criado_em') or '')[:10]})"
               if existente.get("criado_em") else "")
            + ". Só confirme de novo se for de propósito — vai somar "
              "as quantidades outra vez."]
    return jsonify({"ok": True, "nota": nota,
                    "produtos": [_visao_estoque(p) for p in produtos]})


@app.route("/api/nota-entrada", methods=["GET"])
def api_notas_entrada():
    return jsonify({"ok": True, "notas": [
        _nota_publica(n) for n in store.listar_notas_entrada()]})


@app.route("/api/nota-entrada/<nota_id>/arquivo", methods=["GET"])
def api_nota_entrada_arquivo(nota_id):
    nota = store.obter_nota_entrada(nota_id)
    if not nota or not nota.get("arquivo_base64"):
        return erro("Arquivo dessa nota não encontrado.", 404)
    nome = os.path.basename(nota.get("arquivo_nome") or "nota")
    return Response(
        base64.b64decode(nota["arquivo_base64"]),
        mimetype=nota.get("arquivo_tipo") or "application/octet-stream",
        headers={"Content-Disposition":
                 f'attachment; filename="{nome}"',
                 "Cache-Control": "private, no-store"})


@app.route("/api/nota-entrada/confirmar", methods=["POST"])
def api_nota_entrada_confirmar():
    """Confirma a conferência: soma no estoque, atualiza custo/preço,
    cria produto novo quando mandado e registra a compra + arquivo."""
    # dados da conferência: campo "dados" (multipart, junto do arquivo)
    # ou corpo JSON (com arquivo_base64)
    if request.form and request.form.get("dados"):
        try:
            dados = json.loads(request.form["dados"])
        except (TypeError, ValueError):
            return erro("Dados da conferência inválidos. Analise a "
                        "nota de novo.")
    else:
        dados = request.get_json(silent=True) or {}
    try:
        nome_arquivo, tipo, bruto = _ler_arquivo_nota()
    except ValueError as exc:
        return erro(str(exc))
    sha = hashlib.sha256(bruto).hexdigest()
    meta = {
        "fonte": "pdf" if tipo == "application/pdf" else "xml",
        "fornecedor": str(dados.get("fornecedor") or "").strip()[:80],
        "fornecedor_cnpj": re.sub(
            r"\D", "", str(dados.get("fornecedor_cnpj") or ""))[:14],
        "numero": str(dados.get("numero") or "").strip()[:20],
        "serie": str(dados.get("serie") or "").strip()[:10],
        "chave": re.sub(r"\D", "", str(dados.get("chave") or ""))[:44],
        "data_emissao": str(dados.get("data_emissao") or "").strip()[:10],
        "total": round(_nota_numero(dados.get("total")), 2),
    }
    identidade = _identidade_nota(meta, sha)
    existente = store.buscar_nota_entrada(identidade)
    confirmar_duplicada = parse_bool(
        dados.get("confirmar_duplicada"), False)
    if existente and not confirmar_duplicada:
        return jsonify({
            "ok": False, "duplicada": True,
            "nota_existente": _nota_publica(existente),
            "erro": "⚠️ Essa nota já entrou no estoque antes. Se for "
                    "de propósito somar de novo, confirme a duplicidade "
                    "na tela de conferência.",
        }), 409

    itens_brutos = [i for i in (dados.get("itens") or [])
                    if isinstance(i, dict)
                    and parse_bool(i.get("incluir"), True)]
    if not itens_brutos:
        return erro("Nenhum item marcado pra entrar no estoque. "
                    "Marque pelo menos um item na conferência.")

    # valida TUDO antes de mexer no estoque (nada entra pela metade)
    produtos = store.listar_produtos()
    planejados = {}   # chave destino -> plano agregado
    ordem = []
    for bruto_item in itens_brutos:
        nome = re.sub(r"\s+", " ",
                      str(bruto_item.get("nome") or "")).strip()[:120]
        if not nome:
            return erro("Tem item sem nome na conferência. Preencha "
                        "o nome ou desmarque o item.")
        try:
            quantidade = int(round(_nota_numero(
                bruto_item.get("quantidade"))))
        except (TypeError, ValueError):
            quantidade = 0
        if quantidade <= 0:
            return erro(f"Quantidade inválida para “{nome}”: informe "
                        "quantas unidades entram no estoque (1 ou mais) "
                        "ou desmarque o item.")
        custo = round(_nota_numero(bruto_item.get("custo_unitario")), 2)
        preco = bruto_item.get("preco_venda")
        preco = (None if preco in (None, "")
                 else round(_nota_numero(preco), 2))
        if custo < 0 or (preco is not None and preco < 0):
            return erro(f"Custo/preço inválido para “{nome}”.")
        destino_id = str(bruto_item.get("produto_id") or "").strip()
        produto = None
        if destino_id and destino_id != "novo":
            produto = store.obter_produto(destino_id)
            if not produto:
                return erro(f"O produto escolhido para “{nome}” não "
                            "existe mais. Analise a nota de novo.", 404)
        else:
            outro = store.produto_por_nome(nome)
            if outro:
                return erro(
                    f"Já existe um produto chamado “{outro['nome']}” no "
                    "estoque. Na conferência, escolha esse produto no "
                    "item em vez de criar outro igual.", 409)
        categoria = (str(bruto_item.get("categoria") or "").strip()
                     or _categoria_sugerida_nota(nome))
        try:
            ncm = _validar_ncm(bruto_item.get("ncm"))
        except ValueError:
            ncm = ""   # NCM torto da leitura não trava a entrada
        chave_plano = (produto["id"] if produto
                       else "novo:" + _sem_acento_norm(nome))
        plano = planejados.get(chave_plano)
        if plano is None:
            plano = {
                "produto": produto, "nome": nome, "categoria": categoria,
                "codigo": str(bruto_item.get("codigo") or "").strip()[:40],
                "ean": _nota_ean(bruto_item.get("ean")),
                "ncm": ncm, "unidade": str(
                    bruto_item.get("unidade") or "").strip().upper()[:10],
                "quantidade": 0, "custo_total": 0.0, "preco_venda": preco,
                "maioridade": parse_bool(
                    bruto_item.get("maioridade"),
                    _maioridade_sugerida_nota(nome, categoria)),
            }
            planejados[chave_plano] = plano
            ordem.append(chave_plano)
        plano["quantidade"] += quantidade
        plano["custo_total"] += custo * quantidade
        if preco is not None:
            plano["preco_venda"] = preco

    atualizados, sem_imagem, avisos = [], [], []
    itens_registro = []
    for chave_plano in ordem:
        plano = planejados[chave_plano]
        quantidade = plano["quantidade"]
        custo = (round(plano["custo_total"] / quantidade, 2)
                 if quantidade else 0.0)
        produto = plano["produto"]
        if produto is None:
            preco = plano["preco_venda"] or 0.0
            ativo = preco > 0
            if not ativo:
                avisos.append(
                    f"“{plano['nome']}” entrou sem preço de venda: "
                    "ficou FORA do cardápio até você pôr o preço na "
                    "aba Produtos.")
            produto = store.criar_produto({
                "nome": plano["nome"], "codigo": plano["codigo"],
                "ean": plano["ean"], "categoria": plano["categoria"],
                "ncm": plano["ncm"], "preco": preco, "custo": custo,
                "quantidade": quantidade, "estoque_minimo": 6,
                "estoque_meta": 0,
                "fornecedor": meta["fornecedor"],
                "controla_estoque": True, "ativo": ativo,
                "maioridade": plano["maioridade"],
            })
            criado = True
        else:
            criado = False
            atual = _normalizar_produto_estoque(produto)
            campos = {
                "quantidade": int(atual.get("quantidade") or 0)
                              + quantidade,
                "controla_estoque": True,
                "maioridade": plano["maioridade"],
            }
            if custo > 0:
                campos["custo"] = custo
            if plano["preco_venda"] is not None \
                    and plano["preco_venda"] > 0:
                campos["preco"] = plano["preco_venda"]
            # NCM/código/EAN/fornecedor: preenche só se estiver vazio
            # (o que o dono já cadastrou na mão manda)
            if plano["ncm"] and not atual.get("ncm"):
                campos["ncm"] = plano["ncm"]
            if plano["codigo"] and not atual.get("codigo"):
                campos["codigo"] = plano["codigo"]
            if plano["ean"] and not atual.get("ean"):
                campos["ean"] = plano["ean"]
            if meta["fornecedor"] and not atual.get("fornecedor"):
                campos["fornecedor"] = meta["fornecedor"]
            produto = store.atualizar_produto(produto["id"], campos)
        atualizados.append({
            "produto_id": produto["id"], "nome": produto["nome"],
            "criado": criado, "quantidade_somada": quantidade,
            "estoque_agora": int(produto.get("quantidade") or 0),
            "custo": round(parse_valor(produto.get("custo")), 2),
            "preco": round(parse_valor(produto.get("preco")), 2),
            "ativo": parse_bool(produto.get("ativo"), True),
        })
        if not produto.get("imagem_base64"):
            sem_imagem.append({"produto_id": produto["id"],
                               "nome": produto["nome"]})
        itens_registro.append({
            "produto_id": produto["id"], "nome": produto["nome"],
            "codigo": plano["codigo"], "ean": plano["ean"],
            "ncm": plano["ncm"] or str(produto.get("ncm") or ""),
            "unidade": plano["unidade"], "quantidade": quantidade,
            "custo_unitario": custo,
            "valor_total": round(custo * quantidade, 2),
            "criado": criado,
        })

    registro = store.registrar_nota_entrada({
        **meta,
        "identidade": identidade,
        "duplicada_confirmada": bool(existente and confirmar_duplicada),
        "total_itens": round(sum(i["valor_total"]
                                 for i in itens_registro), 2),
        "itens": itens_registro,
        "arquivo_nome": nome_arquivo, "arquivo_tipo": tipo,
        "arquivo_tamanho": len(bruto), "arquivo_sha256": sha,
        "arquivo_base64": base64.b64encode(bruto).decode("ascii"),
    })
    total_unidades = sum(a["quantidade_somada"] for a in atualizados)
    return jsonify({
        "ok": True,
        "mensagem": (f"✅ Nota de entrada confirmada: "
                     f"{len(atualizados)} produto(s), {total_unidades} "
                     "unidade(s) somadas no estoque."),
        "nota": _nota_publica(registro),
        "atualizados": atualizados,
        "produtos_sem_imagem": sem_imagem,
        "avisos": avisos,
    })


# --------------------------------------------------------------------------
# Relatório de vendas pra imprimir (A4 no navegador ou PDF no servidor)
# Só venda paga entra no total; cancelada aparece separada.
# --------------------------------------------------------------------------
def _data_local(iso):
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")) \
            .astimezone(ZoneInfo("America/Sao_Paulo")).date()
    except Exception:
        return None


def _periodo_vendas(args):
    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).date()

    def _parse(valor, padrao):
        try:
            return date.fromisoformat(str(valor))
        except (TypeError, ValueError):
            return padrao
    inicio = _parse(args.get("inicio"), hoje)
    fim = _parse(args.get("fim"), inicio)
    if fim < inicio:
        inicio, fim = fim, inicio
    return inicio, fim


def _pedido_pago(pedido):
    if pedido.get("status") == "cancelado":
        return False
    if pedido.get("pagamento_status") == "aprovado":
        return True
    # pedido antigo (antes da padronização), já entregue/finalizado:
    # foi vendido e recebido no caixa/entrega
    return (pedido.get("pagamento_status") is None
            and pedido.get("status") in ("finalizado", "entregue"))


def _grupo_pagamento(pedido):
    forma = (pedido.get("pagamento") or {}).get("forma")
    if forma in ("pix", "pix_direto"):
        return "pix"
    if forma in ("cartao", "mercadopago"):
        return "cartao"
    if forma == "dinheiro":
        return "dinheiro"
    return "outros"


def relatorio_vendas(inicio, fim):
    pagas, canceladas = [], []
    for p in store.listar_pedidos():
        pag = p.get("pagamento") or {}
        if _pedido_pago(p):
            data_pago = _data_local(pag.get("confirmado_em")
                                    or p.get("atualizado_em")
                                    or p.get("criado_em"))
            if data_pago and inicio <= data_pago <= fim:
                pagas.append(p)
        elif p.get("status") == "cancelado":
            data_canc = _data_local(p.get("atualizado_em")
                                    or p.get("criado_em"))
            if data_canc and inicio <= data_canc <= fim:
                canceladas.append(p)
    pagas.sort(key=lambda p: (p.get("pagamento") or {}).get("confirmado_em")
               or p.get("criado_em") or "")
    canceladas.sort(key=lambda p: p.get("criado_em") or "")

    def soma(lista, grupo=None):
        return dinheiro(sum(float(p.get("total") or 0) for p in lista
                            if grupo is None
                            or _grupo_pagamento(p) == grupo))
    return {
        "inicio": inicio.isoformat(), "fim": fim.isoformat(),
        "nome_loja": "Adega",
        "vendas": pagas, "canceladas": canceladas,
        "totais": {
            "pix": soma(pagas, "pix"),
            "cartao": soma(pagas, "cartao"),
            "dinheiro": soma(pagas, "dinheiro"),
            "geral": soma(pagas),
            "taxas_cartao": dinheiro(sum(
                float((p.get("pagamento") or {}).get("taxa_valor") or 0)
                for p in pagas)),
            "quantidade": len(pagas),
            "canceladas": len(canceladas),
            "valor_cancelado": soma(canceladas),
        },
    }


def _linha_venda(p):
    pag = p.get("pagamento") or {}
    forma = {"pix": "Pix no caixa", "pix_direto": "Pix direto",
             "cartao": "Cartão no caixa", "dinheiro": "Dinheiro",
             "mercadopago": "Mercado Pago"}.get(pag.get("forma"),
                                                pag.get("forma") or "")
    if pag.get("forma") == "mercadopago" and pag.get("metodo_mp"):
        forma += " " + {"credito": "crédito", "debito": "débito",
                        "pix": "Pix", "boleto": "boleto"}.get(
                            pag["metodo_mp"], pag["metodo_mp"])
        if pag.get("metodo_mp") == "credito" and pag.get("parcelas"):
            forma += f" {pag['parcelas']}x"
    quando = pag.get("confirmado_em") or p.get("criado_em") or ""
    try:
        quando_txt = datetime.fromisoformat(
            str(quando).replace("Z", "+00:00")).astimezone(
            ZoneInfo("America/Sao_Paulo")).strftime("%d/%m %H:%M")
    except Exception:
        quando_txt = ""
    itens = ", ".join(
        f"{i.get('quantidade')}x {i.get('nome')}"
        + (" (+ " + ", ".join(a.get("nome") or ""
                              for a in i.get("adicionais") or []) + ")"
           if i.get("adicionais") else "")
        for i in p.get("itens") or [])
    return {"numero": p.get("numero"), "quando": quando_txt,
            "cliente": p.get("cliente") or "",
            "tipo": p.get("tipo") or "", "itens": itens, "forma": forma,
            "recebido": dinheiro(p.get("total") or 0),
            "taxa": dinheiro(pag.get("taxa_valor") or 0),
            "cliente_pagou": dinheiro(pag.get("total_cliente")
                                      or p.get("total") or 0),
            "status": p.get("status")}


@app.route("/api/vendas")
def api_vendas():
    inicio, fim = _periodo_vendas(request.args)
    rel = relatorio_vendas(inicio, fim)
    return jsonify({"ok": True, "inicio": rel["inicio"], "fim": rel["fim"],
                    "nome_loja": rel["nome_loja"],
                    "vendas": [_linha_venda(p) for p in rel["vendas"]],
                    "canceladas": [_linha_venda(p)
                                   for p in rel["canceladas"]],
                    "totais": rel["totais"]})


@app.route("/caixa/vendas")
def tela_vendas_imprimir():
    inicio, fim = _periodo_vendas(request.args)
    rel = relatorio_vendas(inicio, fim)
    return render_template(
        "vendas.html", rel=rel,
        vendas=[_linha_venda(p) for p in rel["vendas"]],
        canceladas=[_linha_venda(p) for p in rel["canceladas"]])


def _pdf_texto(texto):
    return (str(texto).encode("latin-1", "replace")
            .decode("latin-1").replace("\\", "\\\\")
            .replace("(", "\\(").replace(")", "\\)"))


def gerar_pdf_vendas(rel):
    def brl(v):
        return "R$ " + f"{float(v):.2f}".replace(".", ",")
    linhas = [f"Vendas - Adega",
              f"Periodo: {rel['inicio']} a {rel['fim']}", ""]
    for p in rel["vendas"]:
        l = _linha_venda(p)
        linhas.append(f"#{l['numero']} {l['quando']} {l['cliente']}"
                      f" - {l['tipo']} - {l['forma']}"
                      f" - recebido {brl(l['recebido'])}"
                      + (f" (taxa {brl(l['taxa'])}, cliente pagou "
                         f"{brl(l['cliente_pagou'])})" if l["taxa"] else "")
                      + f" - {l['status']}")
        linhas.append(f"   {l['itens']}")
    t = rel["totais"]
    linhas += ["", f"Total Pix: {brl(t['pix'])}",
               f"Total cartao (recebido): {brl(t['cartao'])}",
               f"Total dinheiro: {brl(t['dinheiro'])}",
               f"Taxas do cartao pagas pelos clientes: {brl(t['taxas_cartao'])}",
               f"TOTAL RECEBIDO: {brl(t['geral'])} em {t['quantidade']} venda(s)",
               "", f"Canceladas (fora do total): {t['canceladas']} "
                   f"({brl(t['valor_cancelado'])})"]
    for p in rel["canceladas"]:
        l = _linha_venda(p)
        linhas.append(f"#{l['numero']} {l['quando']} {l['cliente']} - "
                      f"{l['forma']} - {brl(l['recebido'])} - cancelado")
    return gerar_pdf_texto(linhas)


def gerar_pdf_texto(linhas):
    """PDF simples A4, sem pacote extra: linhas de texto paginadas."""
    quebradas = []
    for linha in linhas:
        while len(linha) > 105:
            corte = linha.rfind(" ", 0, 105)
            corte = corte if corte > 40 else 105
            quebradas.append(linha[:corte])
            linha = "   " + linha[corte:].strip()
        quebradas.append(linha)
    paginas = [quebradas[i:i + 48]
               for i in range(0, len(quebradas), 48)] or [[]]
    objetos = []

    def obj(corpo):
        objetos.append(corpo if isinstance(corpo, bytes)
                       else corpo.encode("latin-1", "replace"))
        return len(objetos)
    fonte = obj("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    ids_paginas = []
    for pagina in paginas:
        comandos = ["BT /F1 13 Tf 40 800 Td 15 TL"]
        for i, linha in enumerate(pagina):
            if i:
                comandos.append("T*")
            comandos.append(f"({_pdf_texto(linha)}) Tj")
        comandos.append("ET")
        fluxo = "\n".join(comandos).encode("latin-1", "replace")
        conteudo = obj(b"<< /Length " + str(len(fluxo)).encode()
                       + b" >>\nstream\n" + fluxo + b"\nendstream")
        ids_paginas.append((conteudo, None))
    total_objetos = 2 + len(paginas) * 2 + 1
    id_paginas = total_objetos
    ids = []
    for conteudo, _ in ids_paginas:
        ids.append(obj(f"<< /Type /Page /Parent {id_paginas} 0 R "
                       f"/MediaBox [0 0 595 842] /Contents {conteudo} 0 R "
                       f"/Resources << /Font << /F1 {fonte} 0 R >> >> >>"))
    obj(f"<< /Type /Pages /Kids [{' '.join(f'{i} 0 R' for i in ids)}] "
        f"/Count {len(ids)} >>")
    catalogo = obj(f"<< /Type /Catalog /Pages {id_paginas} 0 R >>")
    saida = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, corpo in enumerate(objetos, 1):
        offsets.append(len(saida))
        saida += f"{i} 0 obj\n".encode() + corpo + b"\nendobj\n"
    xref = len(saida)
    saida += f"xref\n0 {len(objetos) + 1}\n".encode()
    saida += b"0000000000 65535 f \n"
    for off in offsets:
        saida += f"{off:010d} 00000 n \n".encode()
    saida += (f"trailer\n<< /Size {len(objetos) + 1} /Root {catalogo} 0 R >>"
              f"\nstartxref\n{xref}\n%%EOF").encode()
    return bytes(saida)


@app.route("/caixa/vendas.pdf")
def vendas_pdf():
    inicio, fim = _periodo_vendas(request.args)
    rel = relatorio_vendas(inicio, fim)
    nome = f"vendas-{rel['inicio']}-a-{rel['fim']}.pdf"
    return Response(gerar_pdf_vendas(rel), mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="{nome}"'})


# --------------------------------------------------------------------------
# API — pedidos
# --------------------------------------------------------------------------
def _normalizar_itens(itens_brutos):
    """Preço vem do servidor quando o produto existe no estoque (o
    cliente não muda preço); item só do cardápio estático, sem cadastro,
    mantém o preço enviado. Adicional de Copão tem preço do servidor."""
    itens = []
    for bruto in itens_brutos or []:
        nome = (bruto.get("nome") or "").strip()
        if not nome:
            raise ValueError("Cada item precisa de nome.")
        quantidade = int(bruto.get("quantidade") or 1)
        if quantidade < 1:
            raise ValueError(f"Quantidade inválida para {nome}.")
        produto = None
        if bruto.get("produto_id"):
            produto = store.obter_produto(str(bruto["produto_id"]))
        if produto is None:
            produto = store.produto_por_nome(nome)
        if produto is not None and not parse_bool(produto.get("ativo"), True):
            raise ValueError(f"{nome} não está mais no cardápio. "
                             "Atualize a página e tente de novo.")
        preco = (round(parse_valor(produto.get("preco")), 2) if produto
                 else round(float(bruto.get("preco") or 0), 2))
        eh_copao = bool(produto and _sem_acento_norm(
            produto.get("categoria")) == "copao") or nome.lower().startswith("copão") \
            or nome.lower().startswith("copao")
        adicionais = []
        for ad in bruto.get("adicionais") or []:
            if isinstance(ad, str):
                ad_nome, ad_preco = ad, 0.0
            else:
                ad_nome = (ad.get("nome") or "").strip()
                ad_preco = round(float(ad.get("preco") or 0), 2)
            # "2x Gelo de coco" -> preço unitário do servidor x2
            m = re.match(r"^(\d+)\s*x\s+(.*)$", ad_nome, re.IGNORECASE)
            base_nome = m.group(2).strip() if m else ad_nome
            qtd_ad = int(m.group(1)) if m else 1
            preco_servidor = EXTRAS_COPAO_SERVIDOR.get(
                _sem_acento_norm(base_nome))
            if eh_copao and preco_servidor is not None:
                ad_preco = round(preco_servidor * qtd_ad, 2)
            adicionais.append({"nome": ad_nome, "preco": ad_preco})
        unitario = preco + sum(a["preco"] for a in adicionais)
        itens.append({
            "produto_id": produto["id"] if produto else bruto.get("produto_id"),
            "nome": produto.get("nome") if produto else nome,
            "quantidade": quantidade,
            "preco": preco,
            "adicionais": adicionais,
            "observacao": (bruto.get("observacao") or "").strip(),
            "maioridade": parse_bool(
                produto.get("maioridade") if produto
                else bruto.get("maioridade"), False),
            "subtotal": round(unitario * quantidade, 2),
        })
    return itens


@app.route("/api/pedidos", methods=["POST"])
def api_criar_pedido():
    dados = request.get_json(silent=True) or {}
    loja = _config_loja()
    if not loja.get("aberta", True):
        msg = loja.get("mensagem_fechado") or LOJA_PADRAO["mensagem_fechado"]
        horario = (loja.get("horario_texto") or "").strip()
        return erro(f"Loja fechada no momento. {msg}"
                    + (f" Horário: {horario}." if horario else ""), 409)
    telefone = normalizar_telefone(dados.get("telefone")
                                   or dados.get("cliente_telefone"))
    if not telefone:
        return erro("Informe um telefone/WhatsApp válido com DDD, "
                    "ex.: (16) 99175-9685.")
    tipo = (dados.get("tipo") or "").lower()
    if tipo not in TIPOS_VALIDOS:
        return erro("Tipo de pedido inválido: use balcao, retirada ou entrega.")
    pagamento = dados.get("pagamento") or {}
    if isinstance(pagamento, str):
        pagamento = {"forma": pagamento}
    forma = (pagamento.get("forma") or "").lower()
    if forma not in PAGAMENTOS_VALIDOS:
        return erro("Forma de pagamento inválida: use pix_direto, pix, "
                    "cartao, dinheiro ou mercadopago.")
    cfg_mp = _config_mp()
    cfg_pix = _config_pix()
    metodo_mp = (pagamento.get("metodo_mp") or "").lower()
    parcelas = 1
    if forma == "pix_direto" and not _pix_configurado(cfg_pix):
        return erro("O Pix direto ainda não foi configurado pelo dono. "
                    "Escolha Pix/cartão/dinheiro no caixa.", 409)
    if forma == "mercadopago":
        if not _mp_configurado(cfg_mp):
            return erro("Mercado Pago não está ativado/configurado no "
                        "caixa. Escolha Pix, cartão ou dinheiro.", 409)
        if metodo_mp and metodo_mp not in ("credito", "debito", "pix",
                                           "boleto"):
            return erro("Método do Mercado Pago inválido.")
        if metodo_mp and not cfg_mp["metodos"].get(metodo_mp):
            return erro("Esse método está desligado no Mercado Pago "
                        "do caixa. Escolha outra forma de pagamento.", 409)
        if metodo_mp == "credito":
            try:
                parcelas = max(1, min(cfg_mp["parcelas_max"],
                                      int(pagamento.get("parcelas") or 1)))
            except (TypeError, ValueError):
                return erro("Parcelas inválidas.")
    try:
        itens = _normalizar_itens(dados.get("itens"))
    except (TypeError, ValueError) as exc:
        return erro(str(exc))
    if not itens:
        return erro("O pedido precisa de pelo menos um item.")
    if tipo == "entrega" and not (dados.get("endereco") or {}):
        return erro("Pedido de entrega precisa do endereço (com CEP).")

    # Estoque: produto + composição/adicionais do Copão, contra o
    # DISPONÍVEL (estoque menos o reservado aguardando pagamento).
    # Zerado/esgotado não vende. A baixa só acontece na venda paga;
    # até lá este pedido reserva as unidades.
    movimentos = _movimentos_estoque_itens(itens)
    reservado = _reservado_por_produto()
    for mov in movimentos:
        produto = store.obter_produto(str(mov["produto_id"]))
        disponivel = _estoque_disponivel(produto, reservado)
        if disponivel is not None and disponivel < mov["quantidade"]:
            if disponivel <= 0:
                return erro(f"{mov['nome']} esgotou. "
                            "Escolha outro item.", 409)
            return erro(
                f"Estoque insuficiente: {mov['nome']} tem {disponivel} "
                f"unidade(s) livre(s) e o pedido pede "
                f"{mov['quantidade']}.", 409)

    # Maioridade (+18): sem confirmação, o servidor recusa (403).
    contem_maioridade = any(i.get("maioridade") for i in itens)
    maioridade_confirmada = parse_bool(
        dados.get("maioridade_confirmada"), False)
    if contem_maioridade and not maioridade_confirmada:
        return erro("Este pedido tem item para maiores de 18 anos "
                    "(bebida alcoólica/cigarro). Confirme que você é "
                    "maior de 18 anos para finalizar. Será pedido "
                    "documento na entrega/retirada.", 403)

    total = dinheiro(sum(i["subtotal"] for i in itens))
    # Taxa do cartão online incluída (gross-up): cliente paga a taxa,
    # dono recebe o total do pedido. Pix direto/caixa: sem taxa.
    taxa_percent = (taxa_cartao_percent(cfg_mp, metodo_mp, parcelas)
                    if forma == "mercadopago" else 0.0)
    try:
        total_cliente = total_com_taxa(total, taxa_percent)
    except ValueError as exc:
        return erro(str(exc))
    codigo_pagamento = (gerar_codigo_pagamento()
                        if forma == "pix_direto" else None)
    pedido = {
        "itens": itens,
        "tipo": tipo,
        "cliente": (dados.get("cliente") or dados.get("nome") or "").strip(),
        "telefone": telefone,
        "contem_maioridade": contem_maioridade,
        "maioridade_confirmada": maioridade_confirmada if contem_maioridade else False,
        "mesa": str(dados.get("mesa") or "").strip(),
        "endereco": dados.get("endereco") or {},
        "pagamento": {
            "forma": forma,
            "troco_para": pagamento.get("troco_para"),
            "metodo_mp": metodo_mp or None,
            "parcelas": parcelas if forma == "mercadopago" else None,
            "taxa_percent": taxa_percent,
            "taxa_valor": dinheiro(total_cliente - total),
            "total_cliente": total_cliente,
            "status": "aguardando",
            "confirmado_em": None,
            "confirmado_por": None,
        },
        "total": total,  # valor que o dono recebe
        "status": "novo",
        # Toda venda nasce aguardando pagamento (reserva o estoque);
        # confirma no Pix direto/MP/caixa e aí baixa uma vez só.
        "pagamento_status": "aguardando",
        "codigo_pagamento": codigo_pagamento,
        "pagamento_mp": ({"preference_id": None, "checkout_url": None,
                          "payment_id": None, "metodo": None,
                          "tipo_metodo": None, "parcelas": None}
                         if forma == "mercadopago" else None),
        "estoque_movimentos": movimentos,
        "estoque_baixado": False,
        "estoque_devolvido": False,
        # Entrega: código que SÓ o cliente sabe (mostra/fala ao entregador)
        "codigo_confirmacao": (f"{secrets.randbelow(10000):04d}"
                               if tipo == "entrega" else None),
        "entrega_status": "aguardando" if tipo == "entrega" else None,
        "entregador": {"id": None, "nome": "", "foto_url": None,
                       "veiculo": "", "placa": "",
                       "aceito_em": None, "saiu_em": None,
                       "entregue_em": None, "localizacao": None},
        "acoes_entregador": [],
        "impressao": {"status": "pendente", "impresso_em": None, "vezes": 0},
    }
    criado = store.criar_pedido(pedido)
    _notificar_pedido_novo(criado)

    if forma == "pix_direto":
        copia_e_cola = gerar_pix_copia_e_cola(
            cfg_pix["chave"], cfg_pix.get("nome") or "Adega",
            cfg_pix.get("cidade") or "BRASIL", total,
            f"ADEGA{criado['numero']}")
        pag = dict(criado.get("pagamento") or {})
        pag["pix_copia_e_cola"] = copia_e_cola
        criado = store.atualizar_pedido(criado["id"],
                                        {"pagamento": pag}) or criado
        return jsonify({"ok": True, "pedido": criado, "pix": {
            "copia_e_cola": copia_e_cola, "valor": total,
            "qr_url": f"/api/pedidos/{criado['id']}/pix-qr.png",
            "codigo_pagamento": codigo_pagamento,
            "instrucao": "Pague no app do seu banco, direto na conta do "
                         "dono, e mostre o código. Ele confirma no caixa.",
        }}), 201

    if forma == "mercadopago":
        try:
            init_point, pref_id = _criar_checkout_mp(
                criado, cfg_mp, request.url_root)
        except Exception as exc:
            # Pedido fica aguardando pagamento; cliente pode tentar de novo
            # pelo botão "Pagar agora" em Meus pedidos (sem duplicar pedido).
            return jsonify({"ok": True, "pedido": criado,
                            "checkout_url": None,
                            "checkout_erro": str(exc)}), 201
        mp = dict(criado.get("pagamento_mp") or {})
        mp.update({"preference_id": pref_id, "checkout_url": init_point})
        criado = store.atualizar_pedido(
            criado["id"], {"pagamento_mp": mp}) or criado
        return jsonify({"ok": True, "pedido": criado,
                        "checkout_url": init_point}), 201

    return jsonify({"ok": True, "pedido": criado}), 201


@app.route("/api/pedidos/<pedido_id>/pix-qr.png")
def api_pix_qr(pedido_id):
    pedido = store.obter_pedido(pedido_id)
    copia = ((pedido or {}).get("pagamento") or {}).get("pix_copia_e_cola")
    if not copia:
        return erro("QR do Pix não encontrado para este pedido.", 404)
    try:
        return Response(_qr_png(copia), mimetype="image/png")
    except ImportError:
        return erro("Pacote qrcode não instalado no servidor "
                    "(pip install -r requirements.txt). "
                    "Use o Pix copia e cola.", 501)


@app.route("/api/pedidos", methods=["GET"])
def api_listar_pedidos():
    status = request.args.get("status")
    if status and status not in STATUS_VALIDOS:
        return erro(f"Status inválido: use {', '.join(STATUS_VALIDOS)}.")
    return jsonify({"ok": True, "modo": store.modo,
                    "pedidos": store.listar_pedidos(status)})


@app.route("/api/pedidos/<pedido_id>", methods=["GET"])
def api_obter_pedido(pedido_id):
    """Consulta do cliente ao PRÓPRIO pedido (acompanhamento no cardápio).

    Retorna só o necessário para acompanhar: número, status, itens, total,
    tipo, pagamento e horários. Não expõe endereço/cliente nem a lista
    inteira de pedidos (essa é do caixa)."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    return jsonify({"ok": True, "pedido": {
        "id": pedido["id"],
        "numero": pedido.get("numero"),
        "status": pedido.get("status"),
        "itens": pedido.get("itens", []),
        "total": pedido.get("total"),
        "tipo": pedido.get("tipo"),
        "cliente": pedido.get("cliente") or "",
        "mesa": pedido.get("mesa") or "",
        "pagamento": {k: (pedido.get("pagamento") or {}).get(k)
                      for k in ("forma", "troco_para", "metodo_mp",
                                "parcelas", "taxa_percent", "taxa_valor",
                                "total_cliente", "status",
                                "confirmado_em", "confirmado_por",
                                "pix_copia_e_cola")},
        "pagamento_status": pedido.get("pagamento_status"),
        "selo_pagamento": _selo_pagamento(pedido),
        "codigo_pagamento": pedido.get("codigo_pagamento"),
        "pix_qr_url": (f"/api/pedidos/{pedido['id']}/pix-qr.png"
                       if (pedido.get("pagamento") or {}).get(
                           "pix_copia_e_cola") else None),
        "pagamento_mp": {k: (pedido.get("pagamento_mp") or {}).get(k)
                         for k in ("metodo", "tipo_metodo", "parcelas",
                                   "status_mp")},
        "criado_em": pedido.get("criado_em"),
        "atualizado_em": pedido.get("atualizado_em") or pedido.get("criado_em"),
        # Acompanhamento da entrega (só o dono do id salvo no aparelho vê
        # o código; a tela do entregador nunca recebe este campo):
        "codigo_confirmacao": pedido.get("codigo_confirmacao"),
        "entrega_status": pedido.get("entrega_status"),
        "entregador_nome": (pedido.get("entregador") or {}).get("nome") or "",
        "entregador_foto_url": (pedido.get("entregador") or {}).get("foto_url"),
        "entregador_localizacao": (pedido.get("entregador") or {}).get("localizacao"),
        "entrega_aceito_em": (pedido.get("entregador") or {}).get("aceito_em"),
        "entrega_saiu_em": (pedido.get("entregador") or {}).get("saiu_em"),
        "entrega_entregue_em": (pedido.get("entregador") or {}).get("entregue_em"),
        "contem_maioridade": bool(pedido.get("contem_maioridade")),
    }})


@app.route("/api/pedidos/<pedido_id>/status", methods=["PATCH", "PUT", "POST"])
def api_status_pedido(pedido_id):
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    dados = request.get_json(silent=True) or {}
    novo_status = (dados.get("status") or "").lower()
    if novo_status not in STATUS_VALIDOS:
        return erro(f"Status inválido: use {', '.join(STATUS_VALIDOS)}.")
    atual = pedido.get("status")
    if atual == "cancelado" and novo_status != "cancelado":
        return erro("Pedido cancelado não volta. Peça um pedido novo.", 409)
    if atual in ("finalizado", "entregue") and novo_status == "cancelado":
        return erro("Pedido já entregue/finalizado não pode ser "
                    "cancelado (estoque não volta).", 409)
    if novo_status == "cancelado" and atual != "cancelado":
        # Devolve se já tinha baixado; se só reservava, libera a reserva.
        _devolver_estoque_pedido(pedido)
        pagamento = dict(pedido.get("pagamento") or {})
        pagamento["status"] = "cancelado"
        campos = {"status": "cancelado",
                  "pagamento_status": "cancelado",
                  "pagamento": pagamento,
                  "estoque_devolvido": pedido.get("estoque_devolvido", False),
                  "estoque_movimentos": pedido.get("estoque_movimentos")}
        if pedido.get("tipo") == "entrega":
            campos["entrega_status"] = "cancelado"
        atualizado = store.atualizar_pedido(pedido_id, campos)
        return jsonify({"ok": True, "pedido": atualizado})
    atualizado = store.atualizar_status_pedido(pedido_id, novo_status)
    # Finalizar no balcão/retirada pagando no caixa = recebimento na hora.
    # Pix direto/online NÃO confirma sozinho (anti-calote).
    forma = (pedido.get("pagamento") or {}).get("forma")
    if (novo_status in ("finalizado", "entregue")
            and forma in ("pix", "cartao", "dinheiro")
            and atualizado.get("pagamento_status") != "aprovado"):
        atualizado = _confirmar_pagamento(atualizado, "finalizacao_caixa")
    return jsonify({"ok": True, "pedido": atualizado})


@app.route("/api/pedidos/<pedido_id>/confirmar-pix",
           methods=["POST", "PATCH"])
def api_confirmar_pix(pedido_id):
    """Anti-calote do Pix direto: só confirma com o código DESTE pedido
    e depois de ver o dinheiro na conta. Print não é pagamento."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    if (pedido.get("pagamento") or {}).get("forma") != "pix_direto":
        return erro("Este pedido não é de Pix direto.", 409)
    if pedido.get("status") == "cancelado":
        return erro("Este pedido foi cancelado.", 409)
    if pedido.get("pagamento_status") == "aprovado":
        return jsonify({"ok": True, "pedido": pedido,
                        "mensagem": "Pix já estava confirmado."})
    dados = request.get_json(silent=True) or {}
    codigo = str(dados.get("codigo_pagamento")
                 or dados.get("codigo_confirmacao") or "").strip().upper()
    if not pedido.get("codigo_pagamento") or \
            codigo != pedido["codigo_pagamento"]:
        return erro("Código de confirmação não bate com este pedido. "
                    "Confira o valor e o nome no seu banco e o código "
                    "na tela do cliente. Print não é pagamento.", 400)
    if not parse_bool(dados.get("viu_na_conta"), False):
        return erro("Só confirme depois de ver o dinheiro na sua conta.",
                    400)
    atualizado = _confirmar_pagamento(pedido, "dono_pix_direto")
    return jsonify({"ok": True, "pedido": atualizado,
                    "mensagem": "🟢 Pix confirmado! Pedido PAGO."})


@app.route("/api/pedidos/<pedido_id>/confirmar-pagamento",
           methods=["POST", "PATCH"])
def api_confirmar_pagamento(pedido_id):
    """Caixa confirma recebimento no caixa/retirada/entrega
    (Pix/cartão/dinheiro) ou cartão online conferido no app do MP."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    if pedido.get("status") == "cancelado":
        return erro("Este pedido foi cancelado.", 409)
    forma = (pedido.get("pagamento") or {}).get("forma")
    if forma == "pix_direto":
        return erro("Pix direto confirma pelo botão anti-calote, com o "
                    "código do pedido e o dinheiro na conta.", 409)
    if pedido.get("pagamento_status") == "aprovado":
        return jsonify({"ok": True, "pedido": pedido,
                        "mensagem": "Pagamento já estava confirmado."})
    atualizado = _confirmar_pagamento(
        pedido, "dono_mercadopago" if forma == "mercadopago"
        else "caixa")
    return jsonify({"ok": True, "pedido": atualizado,
                    "mensagem": "🟢 Pagamento confirmado! Pedido PAGO."})


# --------------------------------------------------------------------------
# API — entregador
# O entregador digita o NÚMERO do pedido (ex.: 12) ou o id. A resposta
# NUNCA traz codigo_confirmacao: quem sabe o código é o cliente, que
# mostra/fala na entrega; o entregador digita para confirmar.
# --------------------------------------------------------------------------
def _pedido_entregador(codigo):
    codigo = str(codigo or "").strip().lstrip("#")
    pedido = store.obter_pedido_por_numero(codigo) if codigo.isdigit() else None
    return pedido or store.obter_pedido(codigo)


def _visao_entregador(pedido):
    return {
        "id": pedido["id"],
        "numero": pedido.get("numero"),
        "status": pedido.get("status"),
        "entrega_status": pedido.get("entrega_status"),
        "tipo": pedido.get("tipo"),
        "cliente": pedido.get("cliente"),
        "telefone": pedido.get("telefone") or "",
        "endereco": pedido.get("endereco") or {},
        "itens": pedido.get("itens", []),
        "total": pedido.get("total"),
        "pagamento": pedido.get("pagamento", {}),
        "pagamento_status": pedido.get("pagamento_status"),
        "selo_pagamento": _selo_pagamento(pedido),
        "entregador": pedido.get("entregador") or {},
        "acoes_entregador": pedido.get("acoes_entregador") or [],
        "contem_maioridade": bool(pedido.get("contem_maioridade")),
        "criado_em": pedido.get("criado_em"),
        "atualizado_em": pedido.get("atualizado_em"),
    }


def _registrar_acao(pedido, acao, entregador):
    agora = datetime.now(timezone.utc).isoformat()
    acoes = list(pedido.get("acoes_entregador") or [])
    acoes.append({"acao": acao, "em": agora,
                  "entregador": (entregador or {}).get("nome") or ""})
    return agora, acoes


@app.route("/api/entregador/pedidos", methods=["GET"])
def api_entregador_lista():
    """Pedidos de entrega aguardando/em andamento (sem código de confirmação)."""
    pedidos = [p for p in store.listar_pedidos()
               if p.get("tipo") == "entrega"
               and p.get("status") not in ("cancelado", "finalizado", "entregue")
               and p.get("entrega_status") in ("aguardando", "aceito", "saiu_para_entrega")]
    return jsonify({"ok": True, "pedidos": [_visao_entregador(p) for p in pedidos]})


@app.route("/api/entregador/pedidos/<codigo>", methods=["GET"])
def api_entregador_buscar(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("tipo") != "entrega":
        return erro("Este pedido não é de entrega (é balcão/retirada).", 400)
    return jsonify({"ok": True, "pedido": _visao_entregador(pedido)})


@app.route("/api/entregador/pedidos/<codigo>/aceitar", methods=["POST"])
def api_entregador_aceitar(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("tipo") != "entrega":
        return erro("Este pedido não é de entrega.", 400)
    if pedido.get("status") == "cancelado" or pedido.get("entrega_status") == "cancelado":
        return erro("Este pedido foi cancelado.", 409)
    if pedido.get("entrega_status") not in ("aguardando", None):
        return erro("Este pedido já está com um entregador.", 409)
    dados = request.get_json(silent=True) or {}
    entregador = dict(pedido.get("entregador") or {})
    entregador["nome"] = (dados.get("nome") or entregador.get("nome") or "").strip()
    if dados.get("entregador_id"):
        cadastro = store.obter_entregador(str(dados["entregador_id"]))
        if not cadastro:
            return erro("Entregador não encontrado. Faça o cadastro de novo "
                        "na tela do entregador.", 404)
        entregador.update({
            "id": cadastro["id"], "nome": cadastro["nome"],
            "foto_url": _foto_url(cadastro),
            "veiculo": cadastro.get("veiculo") or "",
            "placa": cadastro.get("placa") or "",
        })
    agora, acoes = _registrar_acao(pedido, "aceitou", entregador)
    entregador["aceito_em"] = agora
    atualizado = store.atualizar_pedido(pedido["id"], {
        "entrega_status": "aceito", "entregador": entregador,
        "acoes_entregador": acoes})
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})


@app.route("/api/entregador/pedidos/<codigo>/sair", methods=["POST"])
def api_entregador_sair(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("entrega_status") != "aceito":
        return erro("Primeiro pegue/aceite o pedido, depois marque que saiu.", 409)
    entregador = dict(pedido.get("entregador") or {})
    agora, acoes = _registrar_acao(pedido, "saiu_para_entrega", entregador)
    entregador["saiu_em"] = agora
    campos = {"entrega_status": "saiu_para_entrega", "entregador": entregador,
              "acoes_entregador": acoes}
    if pedido.get("status") in ("novo", "preparando"):
        campos["status"] = "pronto"
    atualizado = store.atualizar_pedido(pedido["id"], campos)
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})


@app.route("/api/entregador/pedidos/<codigo>/localizacao", methods=["POST"])
def api_entregador_localizacao(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    if pedido.get("entrega_status") not in ("aceito", "saiu_para_entrega"):
        return erro("Localização só durante a entrega (pedido aceito/a caminho).", 409)
    dados = request.get_json(silent=True) or {}
    try:
        lat = float(dados["lat"]); lng = float(dados["lng"])
    except (KeyError, TypeError, ValueError):
        return erro("Informe lat e lng válidos.")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return erro("Coordenadas fora do intervalo válido.")
    entregador = dict(pedido.get("entregador") or {})
    entregador["localizacao"] = {
        "lat": lat, "lng": lng,
        "precisao": dados.get("precisao"),
        "atualizado_em": datetime.now(timezone.utc).isoformat(),
    }
    atualizado = store.atualizar_pedido(pedido["id"], {"entregador": entregador})
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})


@app.route("/api/entregador/pedidos/<codigo>/confirmar-entrega", methods=["POST"])
def api_entregador_confirmar(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("entrega_status") == "entregue":
        return erro("Esta entrega já foi confirmada.", 409)
    if pedido.get("entrega_status") != "saiu_para_entrega":
        return erro("Marque que saiu para entrega antes de confirmar.", 409)
    dados = request.get_json(silent=True) or {}
    informado = str(dados.get("codigo_confirmacao") or "").strip()
    if not informado or informado != str(pedido.get("codigo_confirmacao") or ""):
        return erro("Código de confirmação incorreto. Peça o código ao cliente "
                    "e digite de novo.", 403)
    entregador = dict(pedido.get("entregador") or {})
    agora, acoes = _registrar_acao(pedido, "entregou", entregador)
    entregador["entregue_em"] = agora
    atualizado = store.atualizar_pedido(pedido["id"], {
        "entrega_status": "entregue", "status": "finalizado",
        "entregador": entregador, "acoes_entregador": acoes})
    # Pagamento na entrega (Pix/cartão/dinheiro com o entregador):
    # entrega confirmada = recebido. Pix direto/online não confirma
    # sozinho: o dono confere antes (anti-calote).
    forma = (pedido.get("pagamento") or {}).get("forma")
    if (forma in ("pix", "cartao", "dinheiro")
            and atualizado.get("pagamento_status") != "aprovado"):
        atualizado = _confirmar_pagamento(atualizado, "entrega")
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})



# --------------------------------------------------------------------------
# API — cadastro do entregador (nome, telefone, veículo/placa e foto)
# --------------------------------------------------------------------------
def _foto_url(entregador):
    if not entregador or not entregador.get("foto_base64"):
        return None
    versao = str(entregador.get("atualizado_em") or "").replace(":", "").replace("-", "")
    return f"/api/entregadores/{entregador['id']}/foto?v={versao}"


def _visao_entregador_cadastro(e):
    """Cadastro sem a foto em base64 (a foto vai pela URL própria)."""
    return {
        "id": e["id"], "nome": e.get("nome") or "",
        "telefone": e.get("telefone") or "",
        "veiculo": e.get("veiculo") or "", "placa": e.get("placa") or "",
        "foto_url": _foto_url(e), "ativo": e.get("ativo", True),
        "criado_em": e.get("criado_em"), "atualizado_em": e.get("atualizado_em"),
    }


def _ler_foto_enviada():
    """Foto vinda como arquivo (multipart) ou base64/data URI (JSON).

    Retorna (base64, tipo) ou (None, None) se não veio foto.
    Levanta ValueError com mensagem amigável se a foto for inválida.
    A tela já redimensiona para ~512px; aqui só validamos tipo/tamanho.
    """
    bruto = None
    arquivo = None
    if request.files:
        arquivo = request.files.get("foto") or request.files.get("imagem")
    if arquivo is not None and arquivo.filename:
        bruto = arquivo.read()
    else:
        dados = request.get_json(silent=True) or {}
        texto = (dados.get("foto_base64") or dados.get("imagem_base64")
                 or dados.get("foto") or dados.get("imagem") or "")
        if texto:
            if "," in texto and texto.strip().startswith("data:"):
                texto = texto.split(",", 1)[1]
            try:
                bruto = base64.b64decode(texto, validate=True)
            except Exception:
                raise ValueError("Foto inválida: envie uma imagem jpg, png ou webp.")
    if not bruto:
        return None, None
    if len(bruto) > 1536 * 1024:
        raise ValueError("Foto muito grande (máx. 1,5 MB). Tire outra ou "
                         "escolha uma imagem menor.")
    if bruto[:3] == b"\xff\xd8\xff":
        tipo = "image/jpeg"
    elif bruto[:8] == b"\x89PNG\r\n\x1a\n":
        tipo = "image/png"
    elif bruto[:4] == b"RIFF" and bruto[8:12] == b"WEBP":
        tipo = "image/webp"
    else:
        raise ValueError("Foto inválida: envie uma imagem jpg, png ou webp.")
    return base64.b64encode(bruto).decode("ascii"), tipo


def _dados_cadastro():
    if request.files or (request.form and request.form.get("nome")):
        return {k: request.form.get(k, "") for k in
                ("nome", "telefone", "veiculo", "placa")}
    dados = request.get_json(silent=True) or {}
    return {k: dados.get(k, "") for k in ("nome", "telefone", "veiculo", "placa")}


@app.route("/api/entregadores", methods=["GET"])
def api_listar_entregadores():
    return jsonify({"ok": True, "entregadores": [
        _visao_entregador_cadastro(e) for e in store.listar_entregadores()]})


@app.route("/api/entregadores", methods=["POST"])
def api_criar_entregador():
    dados = _dados_cadastro()
    if not (dados.get("nome") or "").strip():
        return erro("Informe o nome do entregador.")
    try:
        foto_base64, foto_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    dados["foto_base64"] = foto_base64
    dados["foto_tipo"] = foto_tipo
    criado = store.criar_entregador(dados)
    return jsonify({"ok": True,
                    "entregador": _visao_entregador_cadastro(criado)}), 201


@app.route("/api/entregadores/<entregador_id>", methods=["GET"])
def api_obter_entregador(entregador_id):
    e = store.obter_entregador(entregador_id)
    if not e:
        return erro("Entregador não encontrado.", 404)
    return jsonify({"ok": True, "entregador": _visao_entregador_cadastro(e)})


@app.route("/api/entregadores/<entregador_id>", methods=["PUT", "PATCH"])
def api_editar_entregador(entregador_id):
    if not store.obter_entregador(entregador_id):
        return erro("Entregador não encontrado.", 404)
    dados = {k: v for k, v in _dados_cadastro().items() if str(v).strip()}
    if "nome" in dados and not dados["nome"].strip():
        return erro("Informe o nome do entregador.")
    try:
        foto_base64, foto_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    if foto_base64:
        dados["foto_base64"] = foto_base64
        dados["foto_tipo"] = foto_tipo
    atualizado = store.atualizar_entregador(entregador_id, dados)
    return jsonify({"ok": True,
                    "entregador": _visao_entregador_cadastro(atualizado)})


@app.route("/api/entregadores/<entregador_id>/foto", methods=["GET", "POST", "PUT"])
def api_foto_entregador(entregador_id):
    e = store.obter_entregador(entregador_id)
    if not e:
        return erro("Entregador não encontrado.", 404)
    if request.method in ("POST", "PUT"):
        try:
            foto_base64, foto_tipo = _ler_foto_enviada()
        except ValueError as exc:
            return erro(str(exc))
        if not foto_base64:
            return erro("Envie a foto (arquivo jpg, png ou webp).")
        atualizado = store.atualizar_entregador(
            entregador_id, {"foto_base64": foto_base64, "foto_tipo": foto_tipo})
        return jsonify({"ok": True,
                        "entregador": _visao_entregador_cadastro(atualizado)})
    if not e.get("foto_base64"):
        return erro("Este entregador ainda não tem foto.", 404)
    return Response(base64.b64decode(e["foto_base64"]),
                    mimetype=e.get("foto_tipo") or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


# --------------------------------------------------------------------------
# API — fila de impressão das notinhas (caixa)
# Todo pedido nasce "pendente". O caixa imprime (automático ou pela fila)
# e marca como impresso; a fila fica no servidor, então recarregar o
# caixa ou fechar/abrir não perde nenhuma notinha.
# --------------------------------------------------------------------------
def _impressao(pedido):
    imp = pedido.get("impressao") or {}
    return {"status": imp.get("status") or "pendente",
            "impresso_em": imp.get("impresso_em"),
            "vezes": int(imp.get("vezes") or 0)}


def _fila_impressao():
    pendentes = [p for p in store.listar_pedidos()
                 if _impressao(p)["status"] == "pendente"
                 and p.get("status") != "cancelado"]
    return sorted(pendentes, key=lambda p: p.get("numero") or 0)


@app.route("/api/impressao/fila", methods=["GET"])
def api_fila_impressao():
    fila = _fila_impressao()
    return jsonify({"ok": True, "pendentes": len(fila), "pedidos": fila})


@app.route("/api/pedidos/<pedido_id>/impressao/marcar-impresso",
           methods=["POST"])
def api_marcar_impresso(pedido_id):
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    imp = _impressao(pedido)
    imp["status"] = "impresso"
    imp["impresso_em"] = datetime.now(timezone.utc).isoformat()
    imp["vezes"] += 1
    atualizado = store.atualizar_pedido(pedido_id, {"impressao": imp})
    return jsonify({"ok": True, "pedido": atualizado})


@app.route("/api/pedidos/<pedido_id>/impressao/marcar-pendente",
           methods=["POST"])
def api_marcar_pendente(pedido_id):
    """Devolve a notinha para a fila (ex.: impressora sem papel)."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    imp = _impressao(pedido)
    imp["status"] = "pendente"
    atualizado = store.atualizar_pedido(pedido_id, {"impressao": imp})
    return jsonify({"ok": True, "pedido": atualizado})


def _notinha_texto(p):
    linhas = ["=" * 40, "ADEGA", f"PEDIDO #{p.get('numero')}",
              (p.get("criado_em") or "")[:16].replace("T", " "),
              f"Tipo: {p.get('tipo') or ''}"]
    if p.get("cliente"):
        linhas.append(f"Cliente: {p['cliente']}")
    if p.get("telefone"):
        linhas.append(f"Telefone: {p['telefone']}")
    if p.get("mesa"):
        linhas.append(f"Mesa: {p['mesa']}")
    end = p.get("endereco") or {}
    if end:
        linhas.append("Endereco: " + ", ".join(str(x) for x in [
            end.get("rua") or end.get("logradouro"), end.get("numero"),
            end.get("complemento"), end.get("bairro"), end.get("cidade"),
            end.get("uf"), ("CEP " + str(end["cep"])) if end.get("cep") else "",
        ] if x))
    linhas.append("-" * 40)
    for item in p.get("itens", []):
        linhas.append(f"{item.get('quantidade')}x {item.get('nome')}  "
                      f"R$ {float(item.get('subtotal') or 0):.2f}".replace(".", ","))
        for ad in item.get("adicionais") or []:
            linhas.append(f"   + {ad.get('nome')}")
        if item.get("observacao"):
            linhas.append(f"   Obs.: {item['observacao']}")
    linhas.append("-" * 40)
    linhas.append(f"TOTAL: R$ {float(p.get('total') or 0):.2f}".replace(".", ","))
    pag = p.get("pagamento") or {}
    linhas.append(f"Pagamento: {pag.get('forma') or ''} - {_selo_pagamento(p)}")
    if pag.get("total_cliente") and float(pag["total_cliente"]) != float(p.get("total") or 0):
        linhas.append(
            f"Cliente pagou: R$ {float(pag['total_cliente']):.2f}".replace(".", ",")
            + f" (taxa cartao R$ {float(pag.get('taxa_valor') or 0):.2f})".replace(".", ","))
    if p.get("codigo_pagamento"):
        linhas.append(f"Codigo Pix: {p['codigo_pagamento']}")
    if pag.get("forma") == "mercadopago":
        mp = p.get("pagamento_mp") or {}
        linhas.append(f"Mercado Pago: {p.get('pagamento_status') or 'aguardando'}"
                      + (f" ({mp.get('metodo')}" if mp.get("metodo") else "")
                      + (f", {mp.get('parcelas')}x" if mp.get("parcelas") else "")
                      + (")" if mp.get("metodo") else ""))
    if pag.get("troco_para"):
        linhas.append(f"Troco para: R$ {float(pag['troco_para']):.2f}".replace(".", ","))
    if p.get("contem_maioridade"):
        linhas.append("*** +18: CONFERIR DOCUMENTO NA ENTREGA/RETIRADA ***")
    if p.get("codigo_confirmacao"):
        linhas.append(f"Codigo de confirmacao: {p['codigo_confirmacao']}")
    nome_ent = (p.get("entregador") or {}).get("nome")
    if nome_ent:
        linhas.append(f"Entregador: {nome_ent}")
    linhas.append("=" * 40)
    return "\n".join(linhas)


@app.route("/api/impressao/fila/arquivo", methods=["GET"])
def api_arquivo_fila():
    """Baixa todas as notinhas pendentes num .txt para imprimir depois.

    Baixar NÃO marca como impresso: a fila continua até imprimir de verdade.
    """
    fila = _fila_impressao()
    texto = "\n\n\n".join(_notinha_texto(p) for p in fila) or \
        "Nenhuma notinha pendente na fila.\n"
    return Response(texto + "\n", mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             "attachment; filename=notinhas-pendentes.txt"})




# --------------------------------------------------------------------------
# Integração iFood (discreta: aba iFood no painel do dono, /dono/ifood).
# Credenciais só por ambiente; sem elas o resto funciona normalmente.
# --------------------------------------------------------------------------
try:
    from ifood_integracao import registrar_ifood as _registrar_ifood
    _registrar_ifood(app, store, sessao_dono_valida,
                     push_fn=_notificar_push_async, tema={'fundo':'#0d0d0d','card':'#1e1e1e','borda':'#3a3527','texto':'#f5f1e6'},
                     voltar_url="/caixa", nome_loja="Adega")
except Exception as _erro_ifood:  # integração nunca derruba o cardápio
    print("Integração iFood não carregou:", _erro_ifood)



# ---------- venda/ativacao: 7 dias gratis + compra + anti-abuso ----------
def _lic_col(nome):
    try:
        store.garantir_conexao()
        return store.db[nome] if store.db is not None else None
    except Exception:
        return None
def _lic_ip():
    return (request.headers.get("X-Forwarded-For","").split(",")[0].strip()
            or request.remote_addr or "")
def _lic_hash(v):
    return hashlib.sha256(str(v or "").strip().lower().encode()).hexdigest()
def _licenca_atual():
    col=_lic_col("licenca")
    return col.find_one({"_id":"licenca"}) if col is not None else None
def _licenca_expirada():
    lic=_licenca_atual()
    return bool(lic and not lic.get("paga") and lic.get("valida_ate") is not None
                and time.time()>float(lic["valida_ate"]))

@app.before_request
def _licenca_bloqueio_caixa():
    if request.path in ("/caixa","/dono","/admin","/estoque") and _licenca_expirada():
        return Response("""<!DOCTYPE html><html lang=pt-BR><head><meta charset=UTF-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Teste encerrado</title></head>
<body style="font-family:system-ui;padding:24px;text-align:center">
<h1>Seu teste grátis de 7 dias acabou</h1>
<p>Para continuar usando o caixa, compre a ativação:</p>
<p><a href="/ativacao" style="font-size:20px;font-weight:800">Comprar ativação →</a></p>
</body></html>""", mimetype="text/html")

@app.route("/api/ativacao/gratis", methods=["POST"])
def api_ativacao_gratis_cardapio():
    dados=request.get_json(force=True,silent=True) or {}
    registro=str(dados.get("registro") or dados.get("whatsapp") or "").strip()
    aparelho=str(dados.get("device_id") or "").strip()
    if not registro:
        return jsonify({"ok":False,"erro":"Informe seu WhatsApp."}),400
    col=_lic_col("testes_gratis"); lic=_lic_col("licenca")
    if col is None or lic is None:
        return jsonify({"ok":False,"erro":"Banco indisponível agora."}),503
    ip=_lic_ip()
    ja=col.find_one({"$or":[{"ip":ip},{"registro_hash":_lic_hash(registro)}]
                     +([{"aparelho":aparelho}] if aparelho else [])})
    if ja:
        return jsonify({"ok":False,"free_acabou":True,
            "erro":"Seu uso grátis acabou. Para continuar, compre a ativação.",
            "comprar":"/ativacao"}),403
    chave="FREE-"+secrets.token_hex(8).upper(); valida_ate=time.time()+7*24*3600
    col.insert_one({"ip":ip,"aparelho":aparelho,"registro_hash":_lic_hash(registro),
                    "chave":chave,"criado_em":time.time(),"valida_ate":valida_ate})
    lic.update_one({"_id":"licenca"},{"$set":{"chave":chave,"tipo":"gratis7d",
        "paga":False,"valida_ate":valida_ate}},upsert=True)
    pac=_lic_col("pacotes")
    if pac is not None:
        pac.update_many({"ativacao_temporaria":True,"valida_ate":{"$lt":time.time()}},
            {"$set":{"status_pacote":"vencido_gratis","ativacao_temporaria":False}})
        pac.insert_one({"chave_ativacao":chave,"ativacao_temporaria":True,
            "tipo_ativacao":"gratis7d","status_pacote":"temporario_gratis",
            "registro":registro,"ip":ip,"aparelho":aparelho,
            "registro_hash":_lic_hash(registro),"criado_em":time.time(),
            "valida_ate":valida_ate})
    return jsonify({"ok":True,"chave":chave,"valida_ate":valida_ate,"dias":7})

@app.route("/api/ativacao/comprar", methods=["POST"])
def api_ativacao_comprar_cardapio():
    token=os.environ.get("ACCESS_TOKEN_LOJA","").strip()
    dados0=request.get_json(force=True,silent=True) or {}
    forma=dados0.get("forma") or "pix"
    preco=float(os.environ.get("PRECO_ATIVACAO_CARTAO" if forma=="cartao" else "PRECO_ATIVACAO","350" if forma=="cartao" else "250") or (350 if forma=="cartao" else 250))
    if not token:
        return jsonify({"ok":False,"erro":"Pagamento ainda não configurado (ACCESS_TOKEN_LOJA)."}),503
    dados=request.get_json(force=True,silent=True) or {}
    chave="ATIV-"+secrets.token_hex(8).upper()
    base=request.host_url.rstrip("/")
    pref={"items":[{"title":"Ativação cardápio digital","quantity":1,
                     "unit_price":preco,"currency_id":"BRL"}],
          "external_reference":chave,
          "back_urls":{"success":base+"/ativacao/sucesso?chave="+chave,
                       "failure":base+"/ativacao","pending":base+"/ativacao"},
          "auto_return":"approved"}
    req=urllib.request.Request("https://api.mercadopago.com/checkout/preferences",
        data=json.dumps(pref).encode(),method="POST",
        headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req,timeout=20) as r:
            resp=json.loads(r.read())
    except Exception as e:
        return jsonify({"ok":False,"erro":"Mercado Pago recusou: "+str(e)[:200]}),502
    col=_lic_col("ativacoes")
    if col is not None:
        col.insert_one({"chave":chave,"status":"pendente","preco":preco,
                        "criado_em":time.time()})
    return jsonify({"ok":True,"chave":chave,"link":resp.get("init_point")})

@app.route("/ativacao/sucesso")
def ativacao_sucesso_cardapio():
    chave=str(request.args.get("chave") or "").strip().upper()
    col=_lic_col("ativacoes"); lic=_lic_col("licenca")
    # confirma no Mercado Pago pelo external_reference antes de liberar
    token=os.environ.get("ACCESS_TOKEN_LOJA","").strip(); aprovado=False
    if token and chave:
        try:
            req=urllib.request.Request(
              "https://api.mercadopago.com/v1/payments/search?external_reference="+chave,
              headers={"Authorization":"Bearer "+token})
            with urllib.request.urlopen(req,timeout=20) as r:
                for pg in json.loads(r.read()).get("results",[]):
                    if pg.get("status")=="approved": aprovado=True
        except Exception:
            pass
    if aprovado and lic is not None:
        lic.update_one({"_id":"licenca"},{"$set":{"chave":chave,"tipo":"paga",
            "paga":True,"valida_ate":None}},upsert=True)
        if col is not None: col.update_one({"chave":chave},{"$set":{"status":"approved"}})
        return Response("<h1>✅ Ativação confirmada!</h1><p>Uso liberado sem prazo. <a href='/caixa'>Abrir o caixa</a></p>",mimetype="text/html")
    return Response("<h1>Pagamento ainda não confirmado</h1><p>Se já pagou, recarregue em instantes. <a href='/ativacao'>Voltar</a></p>",mimetype="text/html")

@app.route("/ativacao")
def ativacao_cardapio():
    return Response("""<!DOCTYPE html><html lang=pt-BR><head><meta charset=UTF-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Comprar ativação — Cardápio Digital</title>
<style>*{box-sizing:border-box}body{margin:0;background:#050208;color:#fff;font-family:system-ui;background-image:radial-gradient(600px 300px at 85% -5%,#7c1d9e55,transparent),radial-gradient(500px 260px at 0% 30%,#1d3a9e44,transparent)}
.wrap{max-width:760px;margin:0 auto;padding:34px 18px 44px}.topo h1{font-size:38px;line-height:1.05;margin:0;text-transform:uppercase}.rosa{color:#ff2ea6}.laranja{color:#ff7a1a}
.topo p{color:#cfc7e8;line-height:1.55}.planos{display:flex;gap:18px;margin-top:22px;overflow-x:auto;scroll-snap-type:x mandatory;padding:20px 4px 22px}
.plano{flex:0 0 86%;scroll-snap-align:center;background:#101014;border-radius:18px;padding:22px;border:1.5px solid}
.pix{border-color:#00e5a0;box-shadow:0 0 22px #00e5a055}.cartao{border-color:#ff7a1a;box-shadow:0 0 22px #ff7a1a55}
.plano h2{margin:0;letter-spacing:2px}.preco{font-size:44px;font-weight:900;margin:12px 0}.pix .preco{color:#00e5a0}.cartao .preco{color:#ff7a1a}
ul{line-height:1.9;color:#e6e1f5;padding-left:20px}button{width:100%;padding:17px;border:0;border-radius:14px;font-size:17px;font-weight:900;cursor:pointer}
.pix button{background:#00e5a0;color:#04150a}.cartao button{background:#ff7a1a;color:#1a0d00}
.gratis{width:100%;background:#22c55e;color:#04150a;margin:18px 0;box-shadow:0 0 18px #22c55e66}
input{width:100%;background:#0a0616;border:1px solid #3a2a5e;color:#fff;border-radius:12px;padding:15px;font-size:16px}
#msg{color:#ffb3b3;line-height:1.5}</style></head><body><div class=wrap>
<div class=topo><h1>Cardápio <span class=rosa>Digital</span><br><span class=laranja>completo</span></h1>
<p>Teste <b>7 dias grátis</b> ou compre a ativação sem prazo, chave na hora.</p></div>
<input id=reg placeholder="Seu WhatsApp">
<button class=gratis id=bf>🎁 Uso grátis 7 dias</button>
<div class=planos>
<div class="plano pix"><h2>⚡ PIX</h2><div class=preco>R$ 250,00</div><ul><li>✔ Ativação sem prazo</li><li>✔ Chave na hora</li><li>✔ Pagamento único</li></ul><button id=bp>COMPRAR AGORA</button></div>
<div class="plano cartao"><h2>💳 CARTÃO</h2><div class=preco>R$ 350,00</div><ul><li>✔ Em até 12x</li><li>✔ Ativação sem prazo</li><li>✔ Chave na hora</li></ul><button id=bc>COMPRAR AGORA</button></div>
</div><p id=msg></p><div id="portfolio" style="display:flex;gap:14px;align-items:center;background:linear-gradient(90deg,#150a24,#0a0616);border:1.5px solid #7c1d9e;border-radius:22px;padding:16px;margin-top:26px;box-shadow:0 0 22px #7c1d9e55">
<img id="ghFoto" src="https://github.com/ferraribilly.png" style="width:72px;height:72px;border-radius:50%;border:3px solid #ff2ea6">
<div style="flex:1;text-align:left">
<div id="ghNome" style="font-weight:900;font-size:18px">William Henrique</div>
<div style="color:#b9a8e8;font-size:14px">@ferraribilly · desenvolvedor do sistema</div>
<div id="ghInfo" style="color:#d8d2ea;font-size:14px;margin-top:4px"></div>
<a href="https://github.com/ferraribilly" target="_blank" style="color:#22c55e;font-weight:800;font-size:14px">Ver portfólio no GitHub →</a>
</div></div>
</div><script>
let dev=localStorage.getItem("aparelho_id");if(!dev){dev=Math.random().toString(36).slice(2)+Date.now();localStorage.setItem("aparelho_id",dev)}
const msg=document.getElementById("msg");
document.getElementById("bf").onclick=async()=>{const r=await(await fetch("/api/ativacao/gratis",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({registro:document.getElementById("reg").value,device_id:dev})})).json();
msg.textContent=r.ok?("Teste ativado por 7 dias! Chave: "+r.chave):(r.erro||"Erro.")};
async function comprar(forma){const r=await(await fetch("/api/ativacao/comprar",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({forma:forma})})).json();
if(r.ok&&r.link)location.href=r.link;else msg.textContent=r.erro||"Erro."}
document.getElementById("bp").onclick=()=>comprar("pix");
document.getElementById("bc").onclick=()=>comprar("cartao");
fetch("https://api.github.com/users/ferraribilly").then(r=>r.json()).then(u=>{
if(u.avatar_url)document.getElementById("ghFoto").src=u.avatar_url;
if(u.name)document.getElementById("ghNome").textContent=u.name;
document.getElementById("ghInfo").textContent=(u.public_repos||0)+" projetos públicos"+(u.location?" · "+u.location:"")+(u.bio?" · "+u.bio:"");
}).catch(()=>{});
</script></body></html>""",mimetype="text/html")

if __name__ == "__main__":
    porta = int(os.environ.get("PORT", "5000"))
    print(f"Adega rodando: cardápio em http://127.0.0.1:{porta}/cardapio "
          f"| caixa em http://127.0.0.1:{porta}/caixa "
          f"| entregador em http://127.0.0.1:{porta}/entregador (modo: {store.modo})")
    if store.modo == "demonstracao":
        print("AVISO: MODO DEMONSTRAÇÃO em memória — configure MONGO_URI no .env "
              "para usar o MongoDB de verdade.")
    app.run(host="0.0.0.0", port=porta, debug=False)

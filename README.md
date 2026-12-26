# Adega — Bebidas & Conveniência (servidor Flask)

Sistema completo de adega: cardápio por QR Code (preto e dourado), caixa
PDV, estoque, entregador com mapa, notinha térmica, **Pix direto na conta
do dono**, **cartão online pelo Mercado Pago com a taxa incluída**,
lista de compra do fornecedor e relatório de vendas — padronizado no
mesmo padrão do Bar do Zé, adaptado à adega (Copão, +18, entrega).
Nome genérico e editável — troque "Adega — Bebidas & Conveniência" pelo
nome da loja nos templates.

## 🔞 Maioridade (+18)

Bebida alcoólica e cigarro são **proibidos para menores de 18 anos**:

- O cardápio mostra aviso visível e selo **+18** nos produtos alcoólicos
  e de tabacaria.
- Para finalizar pedido com item +18, o cliente precisa marcar
  **"Sou maior de 18 anos"**. Sem a confirmação, o cardápio **e o
  servidor** recusam o pedido (HTTP 403) — inclusive ao "pedir de novo"
  pelo histórico, que pede a confirmação outra vez.
- Caixa, notinha impressa e tela do entregador mostram
  **"🔞 +18 — conferir documento"**: confira o documento na
  entrega/retirada. Sem documento ou menor de idade, não entregue.
- No estoque, cada produto tem o campo **"Produto +18"**.

## 🔒 Login do dono/caixa (primeiro acesso)

Caixa (`/caixa`) e estoque (`/estoque`) são protegidos por **senha do
dono**. O cardápio do cliente fica aberto e o entregador continua
entrando com o código do pedido.

1. **Primeiro acesso:** abra `/caixa`, cadastre a empresa (CNPJ com
   **🔎 Buscar** na ReceitaWS, ou na mão) e **crie a senha do dono**
   (mínimo 6 caracteres) na mesma tela. Faça isso **logo depois de
   instalar, antes de divulgar o endereço**: quem abrir primeiro é quem
   cria a senha.
2. A senha fica guardada só como **hash PBKDF2** (nunca em texto puro) e
   o login dura **30 dias** por aparelho (cookie). Botão **🚪 Sair** no
   topo do caixa encerra neste aparelho.
3. **Trocar a senha:** caixa → aba **Pagamentos** → "🔒 Senha do dono"
   (confere a atual; os outros aparelhos logados são desconectados).
4. **Esqueci a senha:** defina a variável de ambiente
   **`DONO_SENHA_REDEFINIR`** com uma senha nova (no `.env` ou na
   hospedagem), **reinicie o serviço** e entre com ela. Depois troque a
   senha na aba Ajustes e **apague a variável** — se ela ficar, todo
   reinício volta a senha pra esse valor.
5. Sem login, as APIs do caixa/estoque/admin respondem **401** sem vazar
   pedido, estoque, chave Pix nem credencial.

> O registro criado **não volta pro primeiro acesso** ao recarregar ou
> reiniciar: com MongoDB ele fica no banco; sem MongoDB (modo
> demonstração) o hash da senha e o cadastro da empresa ficam no arquivo
> local `registro_dono.json` do servidor (não compartilhe nem coloque no
> zip). Na tela de registro dá pra alternar **📝 Criar registro / 🔓 Já
> tenho registro** e entrar pelo login. Em hospedagem com disco
> temporário (ex.: Render sem disco persistente), configure o
> `MONGO_URI` — é o banco que garante o registro entre deploys.

## 💚 Pix direto x 💳 Mercado Pago (blocos separados)

Na aba **Pagamentos** do caixa são dois blocos separados — **salvar um
não apaga o outro**:

- **💚 Bloco verde — Pix direto na sua conta:** chave Pix, nome e cidade
  do recebedor. O cliente paga com **QR Code e copia e cola (BR Code) no
  valor certinho, sem taxa**, direto na conta do dono. Pix direto **não
  confirma sozinho**: o pedido nasce com selo **🟡 AGUARDANDO PIX** e o
  dono confirma no caixa conferindo o dinheiro na conta, digitando o
  **código do pedido** que está na tela do cliente e marcando "Vi esse
  dinheiro na minha conta" (anti-calote — **print não é pagamento**).
  Confirmado, o selo fica **🟢 PAGO** no caixa, em Meus pedidos e na
  tela de apresentar (`/pedido/<id>`).
- **💳 Bloco azul — Cartão pelo Mercado Pago:** ativar, Access Token
  (mascarado, nunca volta pra tela nem vai pro cliente), Public Key,
  métodos, parcelas 1x–12x e **taxas configuráveis** (débito, crédito à
  vista e extra por parcela). No cartão online a **taxa da operadora
  entra no valor que o cliente paga** (gross-up:
  `total = pedido / (1 − taxa/100)`, centavo pra cima) e o **dono recebe
  o valor cheio** do pedido. O cliente vê a taxa e o total antes de
  pagar e pode escolher o Pix direto sem taxa. Tem botão **Testar
  credencial** e os endereços de **webhook/retorno para copiar** e colar
  no painel do Mercado Pago.
- **Pix/cartão/dinheiro no caixa** (balcão, retirada ou na entrega com o
  entregador) continuam como antes: o caixa confirma o recebimento no
  botão **🟢 Confirmar recebimento** (ou ao finalizar/entregar).
- Confirmação automática do cartão (webhook) precisa de **URL pública
  HTTPS** alcançável pelo Mercado Pago; informe essa URL no bloco azul.
  Sem ela, confira no app do Mercado Pago e confirme no pedido.
- **Confira as taxas na sua conta do Mercado Pago**: variam por parcela
  e prazo de recebimento. Se a taxa real for maior que a configurada, a
  diferença sai do bolso do dono. Faça uma compra de teste pequena
  antes de vender de verdade.

## 📦 Estoque (unidades, caixa/fardo, reserva e baixa)

- Estoque contado em **unidades**, com **entrada por caixa/fardo/
  engradado**: presets editáveis (lata 12, long neck 24, garrafa 600
  engradado 24, litrão 12, refrigerante 2L fardo 6, lata de
  refrigerante/energético 12, destilado 12, vinho/espumante 6, cigarro
  pacote com 10 maços, unidade avulsa) e **unidades por caixa editável**
  por produto — a quantidade varia por marca, confira na caixa do
  fornecedor. Também tem entrada/saída manual em unidades e ajuste de
  contagem.
- **Mínimo com alerta**, **meta** de abastecimento (0 = automática:
  mínimo + 1 caixa), **fornecedor + WhatsApp do fornecedor**, foto,
  custo/lucro/margem (só internos, cliente nunca vê) e campo +18.
- **Zerado = esgotado** no cardápio e não vende. Enquanto o pedido
  **aguarda pagamento**, as unidades ficam **reservadas** (não vende a
  mesma lata duas vezes); a **baixa acontece uma vez só, na venda paga**
  (Pix confirmado, cartão aprovado ou recebimento no caixa). **Cancelar
  antes de entregar devolve** o que já baixou (ou libera a reserva).
- **Copão:** além do próprio copão, baixa a **composição** cadastrada
  (o seed já põe Copão com energético baixando 1 lata de energético) e
  o adicional **gelo de coco** baixa 1 Gelo de Coco, quando esses
  produtos existem no estoque. A dose sai da garrafa aberta, sem baixa
  unitária. A composição é editável no produto (ex.:
  `Energético Lata 473ml x1`).

## 🛒 Lista de compra do fornecedor

No estoque, botão **🛒 Lista de compra**: tudo que **zerou ou baixou do
mínimo**, com sugestão em **caixas** até a meta, **agrupado por
fornecedor**. Dá pra **copiar**, mandar no **WhatsApp do fornecedor**,
**imprimir (A4)**, baixar **PDF** e **texto**. Quando a compra chegar,
confira as caixas de cada item e aperte **"✅ Chegou a compra: dar
entrada no estoque"** — entra tudo de uma vez e apertar duas vezes
**não soma de novo** (idempotência).

## 🧾 Nota fiscal de entrada (XML da NF-e ou PDF do DANFE)

No **fim da aba 📦 Estoque**, em **🧾 Nota fiscal de entrada
(XML/PDF)** (fechado — toque pra abrir; só o dono logado): envie o **XML da NF-e** ou o **PDF do DANFE** do fornecedor
(máx. 8 MB). O sistema lê fornecedor, CNPJ, número/série, chave, data,
total e os itens (nome, código/EAN, NCM, quantidade, unidade, custo) e
mostra a **tela de conferência** — **nada entra no estoque sem você
confirmar**. Na conferência dá pra editar quantidade (unidades que
entram), custo e **preço de venda** (sem margem automática: quem decide
é você; produto novo sem preço fica fora do cardápio até pôr o preço),
escolher se o item **soma num produto existente** (o sistema sugere o
casamento por EAN, código ou nome parecido) ou **cria produto novo**
(categoria e +18 sugeridos, editáveis), desmarcar item e adicionar item
na mão. Ao confirmar: soma as quantidades, atualiza o custo, guarda o
**registro da compra com o arquivo da nota** no banco (base64, igual à
foto do produto — sem credencial nova; dá pra baixar o arquivo no
histórico "Notas já lançadas") e pede a **foto dos produtos que ficaram
sem imagem**, um por um, com botão de pular (dá pra fazer depois na aba
Produtos). A **mesma nota/chave não entra duas vezes** sem aviso e
confirmação explícita de duplicidade.

Limites honestos: o **XML é o caminho confiável**. O **PDF** só lê se
tiver texto embutido (DANFE gerado pelo sistema do fornecedor) — foto,
print ou scan não lê, e a leitura do PDF é marcada como "precisa
conferência" porque item pode vir cortado/trocado conforme o gerador do
PDF. Se a nota vier em **caixa/fardo** (unidade CX/FD), confira na
conferência quantas unidades entram e o custo por unidade.

## 🧾 Imprimir vendas + notinha

- Na aba Pedidos, **🧾 Vendas da adega**: escolha o período (sem mexer,
  é hoje) e **imprima em A4** ou baixe o **PDF** gerado no servidor.
  Só venda **paga** entra no total, com **Pix, cartão e dinheiro
  separados** (e as taxas do cartão online pagas pelos clientes);
  **canceladas aparecem separadas**, fora do total.
- A **notinha térmica** de cada pedido continua igual: fila guardada no
  servidor, impressão automática opcional (80/58mm) e arquivo da fila
  para imprimir depois. A notinha mostra o selo AGUARDANDO/PAGO, o
  código do Pix e o +18.

## O que mais tem

- **Cardápio `/cardapio`** — preto/dourado, slogan de abertura, cards com
  foto, busca e categorias em linha rolável: Copão (vodka/whisky/gin com
  energético ou tônica, 500/700ml, adicionais de gelo de coco/maracujá e
  dose extra), Cervejas, Destilados, Vinhos, Refrigerantes e Sucos,
  Energéticos, Águas, Gelo, Cigarros e Tabacaria, Petiscos e
  Conveniência. Carrinho com balcão/retirada/entrega (CEP pela ViaCEP),
  telefone do cliente e as formas de pagamento acima.
- **Meus pedidos** (histórico no aparelho) — status e selo de pagamento
  em tempo real, QR/copia e cola do Pix, código, mapa do entregador,
  **pedir de novo** (respeita esgotado/estoque e usa o **preço atual**;
  +18 confirma de novo), **limpar histórico**, total gasto e limite de
  **50 pedidos**, tudo no `localStorage` do celular, **sem banco** para
  o histórico antigo.
- **Caixa `/caixa`** — PDV alinhado no computador e no celular, colunas
  Novos/Preparando/Prontos, total pago de hoje, abrir/fechar loja com
  mensagem, anti-calote do Pix, imprimir vendas e notinhas.
- **Entregador `/entregador`** — cadastro com foto, veículo e placa;
  pega o pedido pelo número, sai compartilhando a localização e
  confirma com o **código de 4 dígitos** do cliente. Vê o selo
  PAGO/AGUARDANDO do pedido.
- **MongoDB** com modo demonstração em memória quando não há
  `MONGO_URI` (produtos/pedidos não persistem ao reiniciar nesse modo;
  registro do dono/empresa persiste no arquivo local do servidor).


## 🔔 Notificações push pro dono (pedido novo / pagamento aprovado)

No topo do caixa tem o botão discreto **🔔 Ativar notificações neste
aparelho** (na mesma linha dos links Cardápio/Entregador). O dono clica,
aceita a permissão do navegador **só naquele aparelho** e passa a
receber aviso mesmo com o caixa fechado:

- **🍺 Pedido novo na Adega** — número, valor e mesa/entrega/retirada/
  balcão (sem nome, telefone nem endereço na tela bloqueada).
- **💰 Pagamento aprovado** — quando o Mercado Pago confirma sozinho
  pelo webhook. Confirmação que o próprio dono faz no caixa (Pix
  direto, recebimento) não gera push pra ele mesmo.

Tocar no aviso abre o caixa (`/caixa`). O mesmo botão desativa neste
aparelho. Cada aparelho do dono ativa separado; assinatura expirada é
apagada do banco sozinha (coleção `push_subscriptions` no MongoDB; em
modo demonstração fica em memória e some ao reiniciar).

### Configurar (uma vez)

As chaves VAPID ficam **só em variável de ambiente** — nunca no código
nem no zip. Gere um par (depois de `pip install -r requirements.txt`):

```bash
python - <<'PY'
import base64
from py_vapid import Vapid02
v = Vapid02(); v.generate_keys()
pub = v.public_key.public_numbers()
publica = base64.urlsafe_b64encode(
    b"\x04" + pub.x.to_bytes(32, "big") + pub.y.to_bytes(32, "big")
).decode().rstrip("=")
privada = base64.urlsafe_b64encode(
    v.private_key.private_numbers().private_value.to_bytes(32, "big")
).decode().rstrip("=")
print("VAPID_PUBLIC_KEY=" + publica)
print("VAPID_PRIVATE_KEY=" + privada)
PY
```

No **Render**: serviço → **Environment** → adicione
`VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` (guarde como senha, não
compartilhe) e `VAPID_SUBJECT=mailto:seu@email.com`, salve e reinicie/
redeploy. Local, os mesmos nomes vão no `.env` (modelo no
`.env.example`). Sem as três, o botão avisa que falta configurar e
nada quebra. Se um dia trocar o par de chaves, desative e ative de
novo em cada aparelho.

### Limites honestos

- **HTTPS obrigatório** (o Render já entrega https; `localhost` serve
  pra testar no próprio computador). IP da rede local sem HTTPS não
  ativa.
- **Permissão é por aparelho e por navegador**: ativou no celular, o
  computador continua sem aviso até ativar lá também. Se negar a
  permissão, só libera de novo nas configurações do navegador.
- **iPhone/iPad**: push só funciona com o caixa **instalado na tela de
  início** (Safari → Compartilhar → Adicionar à Tela de Início, iOS
  16.4+) e ativando por esse ícone — aba comum do Safari não recebe.
- **Som/vibração** quem manda é o aparelho (modo silencioso, não
  perturbe e configurações de notificação do navegador/app podem
  segurar o aviso); o sistema pede urgência alta e vibração, mas não
  fura o silencioso.
- Aparelho desligado/sem internet recebe quando voltar (o aviso fica
  guardado no serviço de push por até 1 hora); depois disso, o pedido
  continua no caixa normalmente.

## Como rodar

```bash
cd adega-servidor
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # ajuste MONGO_URI/MONGO_DB se for usar MongoDB
python seed.py         # popula os 34 produtos de adega (preços de exemplo)
python app.py          # http://127.0.0.1:5000/cardapio
```

Rotas: `/cardapio` (cliente/QR Code), `/caixa`, `/estoque`, `/produtos`
e `/ajustes` (dono, com senha; `/pagamentos` abre Ajustes), `/entregador`,
`/pedido/<id>` (tela PAGO pra apresentar). As abas do dono são as mesmas
do Bar do Zé: 📋 Pedidos · 📦 Estoque · 🍺 Produtos · ⚙️ Ajustes.
No celular na mesma rede Wi-Fi, troque `127.0.0.1` pelo IP do computador.
**Primeiro acesso:** abra `/caixa` e crie a senha do dono antes de
divulgar o endereço.

## Configurar

- **MongoDB**: coloque `MONGO_URI` (local ou Atlas) e `MONGO_DB=adega`
  no `.env`, rode `python seed.py` uma vez. Sem isso, modo demonstração.
- **Estoque** (aba 📦, igual ao Bar do Zé): cartões por produto com
  **Entrar caixa(s)**, unidades avulsas, corrigir contagem, mínimo/meta/
  fornecedor e **🛒 Lista de compra**. **Produtos** (aba 🍺): adicionar/
  editar produto, foto, preço, custo, +18 e embalagem por caixa.
  Preços do seed são exemplo; custo nasce zerado — informe o custo de
  compra de cada um para o lucro ficar certo.
- **Pix direto**: aba Ajustes → bloco verde → chave, nome, cidade e
  ativar. Teste com um pedido pequeno e confira o valor/nome no banco
  antes de confirmar no caixa.
- **Mercado Pago**: pegue Access Token e Public Key em
  mercadopago.com.br/developers, cole no bloco azul, ajuste as **taxas
  da sua conta**, teste a credencial e ative. Para confirmação
  automática, URL pública HTTPS + webhook copiado do bloco azul.
- **Impressora**: deixe a térmica como padrão; para imprimir sem janela,
  Chrome em modo quiosque:
  `chrome --kiosk --kiosk-printing http://127.0.0.1:5000/caixa`.
  Sem impressora, as notinhas ficam na fila para imprimir depois.

## Segurança e limites

- Caixa/estoque/pagamentos exigem a **senha do dono**; cardápio e tela
  do entregador são abertos por desenho (entregador confirma com o
  código do cliente). Não compartilhe a senha nem o Access Token.
- A confirmação de maioridade no cardápio não substitui a conferência
  de documento na entrega/retirada.
- Pix direto não tem confirmação automática: só entregue com o selo
  **🟢 PAGO**. Pedido aguardando pagamento reserva o estoque até pagar
  ou o caixa cancelar.
- Localização do entregador depende da permissão do navegador dele
  (em geral exige HTTPS ou rede local confiável) e o mapa precisa de
  internet no celular do cliente.
- Modo demonstração não persiste pedidos nem configuração em memória;
  o registro do dono (hash) e o cadastro da empresa persistem no
  arquivo local `registro_dono.json` (ou no caminho de
  `ADEGA_REGISTRO_LOCAL`). Se o MongoDB voltar depois de uma queda na
  subida, o servidor reconecta e migra esse registro pro banco sem
  sobrescrever o que já estiver lá.

## 🏪 Cadastro da loja pelo CNPJ (ReceitaWS)

O cadastro da empresa fica no **primeiro acesso**, na mesma tela em que
o dono cria a senha (não na aba Ajustes): digite o CNPJ e aperte
**🔎 Buscar** — nome fantasia, razão social, endereço, cidade/UF,
telefone e e-mail preenchem sozinhos pela ReceitaWS, com resuminho
discreto (situação cadastral, Simples Nacional, MEI/SIMEI, atividade
principal e última atualização da Receita). Confira e corrija na mão:
**o que ficar nos campos é o que vale**. Nada salva sozinho: o cadastro
só é gravado junto quando você confirma criando a senha. Se a consulta
falhar (CNPJ inválido/não encontrado, limite, cota ou API fora), nada
trava — preencha na mão ou deixe em branco e crie a senha do mesmo
jeito.

- **Sem token:** API pública da ReceitaWS (sem autenticação, limite
  baixo — poucas consultas por minuto, só dados em cache).
- **Com plano comercial:** defina a variável de ambiente
  **`RECEITAWS_TOKEN`** (no `.env` local ou nas variáveis da hospedagem,
  ex.: Render → Environment) e reinicie o serviço. O token fica só no
  servidor: nunca vai para código, tela, zip ou cliente. Não cole o
  token em nenhum campo do sistema.
- A consulta só funciona no primeiro acesso (ainda sem senha criada)
  ou com o dono logado, tem cache de 24h no servidor e **não salva nada
  sozinha** — só preenche a tela; quem manda é o manual editável,
  gravado ao criar a senha.

## Integração iFood

Aba discreta **iFood** no painel do dono (`/dono/ifood`), sem mudar as
telas existentes:

- **Conectar**: códigozinho de vínculo (o dono autoriza no Portal do
  Parceiro, sem entregar senha), escolha da loja, refresh automático do
  token e desconectar. `IFOOD_CLIENT_ID`/`IFOOD_CLIENT_SECRET` só por
  variável de ambiente; tokens só no servidor/banco.
- **Produtos**: traz catálogo/categorias/foto/preço/adicionais com
  conferência editável (estoque, custo, preço de venda, marcar/desmarcar,
  casar com produto existente) e cria/atualiza produto + estoque sem
  duplicar. Catálogo avançado: preço/status/código PDV, quantidade
  máxima vendável, itens vendáveis/bloqueados, versão.
- **Pedidos**: eventos a cada 30s com ACK depois de processar, detalhe,
  confirmar/preparando/pronto/despachar/cancelar com motivo, rastreio,
  baixa de estoque uma vez só por código PDV, devolução no cancelamento
  e push pro dono em pedido novo.
- **Loja**: status, pausas, horários, tempo de preparo, QR de check-in.
- **Financeiro**: vendas, repasse, pagamentos, ocorrências, recebíveis,
  benefícios e arquivo de conciliação do mês.
- **Avaliações** (listar/resumo/responder), **Promoções**, **Analytics**
  D-1, **entregador iFood** (Shipping), **logística** do entregador
  próprio, **picking** e **item de mercado** (só com módulo liberado).

Sem credencial ou sem homologação de um módulo, a tela mostra aviso
claro e o resto do cardápio continua funcionando. Produção exige
homologação da aplicação em cada módulo no iFood Developer.

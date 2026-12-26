"""
Popula o estoque inicial da Adega (bebidas, cigarro e conveniência).

Uso:  python seed.py            (quantidade inicial padrão: 20 por item)
      python seed.py 50         (quantidade inicial: 50 por item)

Não apaga nem sobrescreve nada: só insere os itens que ainda não existem
(comparando pelo nome). Preços são de exemplo — ajuste no estoque.
Custo nasce zerado/editável. Itens com maioridade=True são +18 (bebida
alcoólica/cigarro): o cardápio exige confirmação de maioridade e a
entrega/retirada exige conferência de documento.
Cada item já nasce com embalagem/unidades por caixa (lata 12, long neck
24, garrafa 600 engradado 24, refrigerante 2L fardo 6 etc.), fornecedor
de exemplo e, nos Copões com energético, a composição que baixa 1 lata
de energético junto. Tudo editável nas abas Estoque/Produtos do caixa — a
quantidade por caixa varia por marca, confira na caixa do fornecedor.
Com MONGO_URI no .env grava no MongoDB; sem ele, roda em memória e avisa.
"""
import sys

from app import store

# (nome, categoria, preço, maioridade +18, descrição)
ITENS = [
    ("Copão Vodka + Energético 500ml", "Copão", 15.00, True, "Copão de 500ml com dose de vodka, energético e gelo. Pronto pra beber."),
    ("Copão Vodka + Energético 700ml", "Copão", 20.00, True, "Copão de 700ml com dose de vodka, energético e gelo. Pronto pra beber."),
    ("Copão Whisky + Energético 500ml", "Copão", 20.00, True, "Copão de 500ml com dose de whisky, energético e gelo. Pronto pra beber."),
    ("Copão Whisky + Energético 700ml", "Copão", 25.00, True, "Copão de 700ml com dose de whisky, energético e gelo. Pronto pra beber."),
    ("Copão Gin + Tônica 500ml", "Copão", 18.00, True, "Copão de 500ml com dose de gin, água tônica, gelo e limão. Pronto pra beber."),
    ("Copão Gin + Energético 700ml", "Copão", 22.00, True, "Copão de 700ml com dose de gin, energético e gelo. Pronto pra beber."),
    ("Cerveja Lata 350ml", "Cervejas", 5.50, True, "Lata de 350ml bem gelada. Escreva a marca que você quer na observação."),
    ("Cerveja Long Neck 330ml", "Cervejas", 8.00, True, "Long neck de 330ml bem gelada."),
    ("Cerveja Garrafa 600ml", "Cervejas", 12.00, True, "Garrafa de 600ml bem gelada, pra dividir."),
    ("Pack Cerveja Lata 12un", "Cervejas", 54.00, True, "Pack com 12 latas de 350ml bem geladas."),
    ("Vodka 1L", "Destilados", 39.90, True, "Garrafa de vodka de 1 litro."),
    ("Whisky 1L", "Destilados", 99.90, True, "Garrafa de whisky de 1 litro."),
    ("Gin 750ml", "Destilados", 59.90, True, "Garrafa de gin de 750ml, perfeito pro drink."),
    ("Cachaça 1L", "Destilados", 24.90, True, "Garrafa de cachaça de 1 litro."),
    ("Vinho Tinto Suave 750ml", "Vinhos", 29.90, True, "Vinho tinto suave de 750ml."),
    ("Vinho Branco Seco 750ml", "Vinhos", 34.90, True, "Vinho branco seco de 750ml, sirva gelado."),
    ("Espumante 750ml", "Vinhos", 49.90, True, "Espumante de 750ml bem gelado, pra comemorar."),
    ("Refrigerante Lata", "Refrigerantes e Sucos", 6.00, False, "Lata de 350ml bem gelada. Escreva o sabor na observação."),
    ("Refrigerante 600ml", "Refrigerantes e Sucos", 9.00, False, "Garrafa de 600ml bem gelada."),
    ("Refrigerante 2 Litros", "Refrigerantes e Sucos", 14.00, False, "Garrafa de 2 litros bem gelada."),
    ("Suco Natural", "Refrigerantes e Sucos", 12.00, False, "Suco natural de 400ml bem gelado."),
    ("Energético Lata 473ml", "Energéticos", 14.90, False, "Lata de energético de 473ml bem gelada."),
    ("Energético 2 Litros", "Energéticos", 19.90, False, "Garrafa de energético de 2 litros."),
    ("Água Mineral", "Águas", 4.00, False, "Água mineral sem gás, 500ml bem gelada."),
    ("Água com Gás", "Águas", 5.00, False, "Água mineral com gás, 500ml bem gelada."),
    ("Gelo 5kg", "Gelo", 15.00, False, "Saco de gelo em cubos de 5kg."),
    ("Gelo de Coco", "Gelo", 6.00, False, "Gelo de coco pra deixar o drink perfeito."),
    ("Cigarro Maço", "Cigarros e Tabacaria", 12.00, True, "Maço de cigarro. Escreva a marca na observação."),
    ("Isqueiro", "Cigarros e Tabacaria", 6.00, True, "Isqueiro descartável."),
    ("Seda", "Cigarros e Tabacaria", 4.00, True, "Pacote de seda."),
    ("Amendoim", "Petiscos e Conveniência", 8.00, False, "Amendoim torrado e salgado."),
    ("Salgadinho", "Petiscos e Conveniência", 7.00, False, "Pacote de salgadinho. Escreva o sabor na observação."),
    ("Chocolate", "Petiscos e Conveniência", 6.00, False, "Barra de chocolate."),
    ("Amendoim Pacote Grande", "Petiscos e Conveniência", 14.00, False, "Pacote grande de amendoim pra turma."),
]


def embalagem_do_item(nome, categoria):
    """Preset de caixa/fardo por tipo de produto (editável no estoque)."""
    n = nome.lower()
    if "long neck" in n:
        return 24, "Long neck — caixa com 24"
    if "garrafa 600" in n:
        return 24, "Garrafa 600 ml — engradado com 24"
    if "2 litros" in n:
        return 6, "Refrigerante 2 L — fardo com 6"
    if "lata" in n:
        return 12, "Lata — caixa com 12"
    if categoria == "Destilados":
        return 12, "Destilado — caixa com 12 garrafas"
    if categoria == "Vinhos":
        return 6, "Vinho/espumante — caixa com 6 garrafas"
    if "cigarro" in n:
        return 10, "Cigarro — pacote com 10 maços"
    return 1, "Unidade avulsa (sem caixa)"


def fornecedor_do_item(categoria):
    if categoria == "Cigarros e Tabacaria":
        return "Distribuidora de tabacaria"
    if categoria == "Petiscos e Conveniência":
        return "Atacadista"
    return "Distribuidora de bebidas"


def composicao_do_item(nome, categoria):
    """Copão com energético baixa 1 lata de energético junto (a dose sai
    da garrafa aberta, sem controle unitário). Editável no estoque."""
    if categoria == "Copão" and "Energético" in nome:
        return [{"nome": "Energético Lata 473ml", "quantidade": 1}]
    return []


def main():
    quantidade = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    if store.modo == "demonstracao":
        print("AVISO: sem MongoDB (MONGO_URI) — rodando em memória, nada será salvo.")
        print("Configure o .env e rode de novo para gravar de verdade.\n")
    criados = pulados = 0
    for nome, categoria, preco, maioridade, descricao in ITENS:
        if store.produto_por_nome(nome):
            pulados += 1
            continue
        por_caixa, embalagem = embalagem_do_item(nome, categoria)
        store.criar_produto({
            "nome": nome, "categoria": categoria, "preco": preco,
            "custo": 0, "descricao": descricao, "ativo": True,
            "maioridade": maioridade,
            "quantidade": quantidade, "estoque_minimo": 5,
            "estoque_meta": 0,  # automática: mínimo + 1 caixa
            "unidades_por_caixa": por_caixa, "embalagem": embalagem,
            "fornecedor": fornecedor_do_item(categoria),
            "fornecedor_whatsapp": "",
            "composicao": composicao_do_item(nome, categoria),
            "controla_estoque": True,
        })
        criados += 1
        print(f"  + {nome} ({categoria}) R$ {preco:.2f}"
              f"{' [+18]' if maioridade else ''} — estoque {quantidade}"
              f" · {embalagem}")
    print(f"\nPronto: {criados} produto(s) criado(s), {pulados} já existia(m). "
          f"Modo: {store.modo}.")


if __name__ == "__main__":
    main()

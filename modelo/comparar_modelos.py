import os

import numpy as np
import pandas as pd
from sklearn.dummy import DummyClassifier
from sklearn.ensemble import ExtraTreesClassifier, HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.metrics import accuracy_score, f1_score
from sklearn.model_selection import GroupKFold

from config.db.conexao import conexao_pgsql
from modelo.treinar import VARIAVEIS, prever_vizinho

PASTA_RESULTADOS = "resultados"
CLASSES = ["ciclo_20", "ciclo_21", "empate", "nao_indicado"]

LOCALIZACAO = ["latitude", "longitude"]
CONTEXTO = ["cod_solo", "ordem_na_safra"]
CLIMA = [
    "temp_media_hist", "temp_min_media_hist", "temp_max_media_hist", "chuva_safra_hist",
    "gdd_safra_hist", "dias_acima_30_hist", "dias_acima_35_hist", "dias_secos_hist",
    "gdd_120d", "chuva_120d", "dias_acima_30_120d", "dias_acima_35_120d", "dias_secos_120d",
    "tmin_media_30d", "dias_frio_30d",
]
PRODUCAO = ["rendimento_medio_hist"]
CLIMA_140 = ["gdd_140d", "chuva_140d", "dias_acima_30_140d", "dias_acima_35_140d", "dias_secos_140d"]


def novos_modelos():
    modelos = {
        "random_forest": RandomForestClassifier(n_estimators=300, class_weight="balanced", random_state=42, n_jobs=-1),
        "extra_trees": ExtraTreesClassifier(n_estimators=300, class_weight="balanced", random_state=42, n_jobs=-1),
        "gradient_boosting": HistGradientBoostingClassifier(class_weight="balanced", random_state=42),
    }
    return modelos


# clima nos 140 dias depois do plantio (ciclo medio do Grupo II), media dos anos
def clima_140_dias(engine):
    sql = """
    WITH inicio AS (
        SELECT
            id_municipio,
            dia AS data_plantio,
            (EXTRACT(MONTH FROM dia)::int - 1) * 3 +
            CASE
                WHEN EXTRACT(DAY FROM dia) = 1 THEN 1
                WHEN EXTRACT(DAY FROM dia) = 11 THEN 2
                ELSE 3
            END AS decendio
        FROM silver.clima_diario
        WHERE EXTRACT(DAY FROM dia) IN (1, 11, 21)
    ),
    janela AS (
        SELECT
            i.id_municipio,
            i.decendio,
            SUM(d.gdd) AS gdd_140d,
            SUM(d.chuva) AS chuva_140d,
            COUNT(*) FILTER (WHERE d.tmax > 30) AS dias_acima_30_140d,
            COUNT(*) FILTER (WHERE d.tmax > 35) AS dias_acima_35_140d,
            COUNT(*) FILTER (WHERE d.chuva < 1) AS dias_secos_140d
        FROM inicio i
        JOIN silver.clima_diario d
            ON d.id_municipio = i.id_municipio
           AND d.dia >= i.data_plantio
           AND d.dia < i.data_plantio + 140
        GROUP BY i.id_municipio, i.decendio, i.data_plantio
        HAVING COUNT(d.dia) = 140
    )
    SELECT
        id_municipio,
        decendio,
        AVG(gdd_140d) AS gdd_140d,
        AVG(chuva_140d) AS chuva_140d,
        AVG(dias_acima_30_140d) AS dias_acima_30_140d,
        AVG(dias_acima_35_140d) AS dias_acima_35_140d,
        AVG(dias_secos_140d) AS dias_secos_140d
    FROM janela
    GROUP BY id_municipio, decendio
    """
    return pd.read_sql(sql, engine)


# valida com GroupKFold por microrregiao e devolve a previsao de cada linha
def validar(df, variaveis, modelo):
    kfold = GroupKFold(n_splits=5)
    previsto = pd.Series(index=df.index, dtype=object)
    f1_folds = []

    for indices_treino, indices_teste in kfold.split(df, df["alvo"], df["microrregiao"]):
        treino = df.loc[indices_treino]
        teste = df.loc[indices_teste]

        X_treino = treino[variaveis]
        X_teste = teste[variaveis]

        modelo.fit(X_treino, treino["alvo"])
        previsto.loc[indices_teste] = modelo.predict(X_teste)
        f1_folds.append(f1_score(teste["alvo"], previsto.loc[indices_teste], average="macro"))

    return previsto, f1_folds


def metricas(nome, y, previsto, f1_folds, experimento):
    linha = {}
    linha["experimento"] = experimento
    linha["modelo"] = nome
    linha["acuracia"] = round(accuracy_score(y, previsto), 4)
    linha["f1_macro"] = round(f1_score(y, previsto, average="macro"), 4)
    linha["f1_macro_desvio_folds"] = round(float(np.std(f1_folds)), 4)
    linha["f1_ponderado"] = round(f1_score(y, previsto, average="weighted"), 4)

    f1_classes = f1_score(y, previsto, average=None, labels=CLASSES)
    for i in range(len(CLASSES)):
        linha["f1_" + CLASSES[i]] = round(f1_classes[i], 4)

    # parte 1 da recomendacao: janela (indicado x nao indicado)
    janela_real = np.where(y == "nao_indicado", "nao_indicado", "indicado")
    janela_prev = np.where(previsto == "nao_indicado", "nao_indicado", "indicado")
    linha["f1_macro_janela"] = round(f1_score(janela_real, janela_prev, average="macro"), 4)

    # parte 2: grupo, so nos decendios que o ZARC indica
    indicados = y != "nao_indicado"
    linha["f1_macro_grupo"] = round(f1_score(y[indicados], previsto[indicados], average="macro",
                                             labels=["ciclo_20", "ciclo_21", "empate"]), 4)

    print(experimento, "|", nome, "| macro-F1", linha["f1_macro"], "+-", linha["f1_macro_desvio_folds"])
    return linha


def comparar(engine=None):
    if engine is None:
        engine = conexao_pgsql()

    os.makedirs(PASTA_RESULTADOS, exist_ok=True)

    df = pd.read_sql("SELECT * FROM gold.dataset_treino", engine)
    df = df.merge(clima_140_dias(engine), on=["id_municipio", "decendio"], how="left")
    df = df.reset_index(drop=True)
    y = df["alvo"]

    resultados = []

    # 1) baselines
    print("== Baselines ==")
    previsto, f1_folds = validar(df, VARIAVEIS, DummyClassifier(strategy="most_frequent"))
    resultados.append(metricas("baseline_mais_frequente", y, previsto, f1_folds, "1_algoritmos"))

    kfold = GroupKFold(n_splits=5)
    previsto = pd.Series(index=df.index, dtype=object)
    f1_folds = []
    for indices_treino, indices_teste in kfold.split(df, y, df["microrregiao"]):
        previsto.loc[indices_teste] = prever_vizinho(df.loc[indices_treino], df.loc[indices_teste])
        f1_folds.append(f1_score(y.loc[indices_teste], previsto.loc[indices_teste], average="macro"))
    resultados.append(metricas("baseline_vizinho", y, previsto, f1_folds, "1_algoritmos"))

    # 2) algoritmos supervisionados com as 20 variaveis
    print("== Algoritmos ==")
    modelos = novos_modelos()
    for nome in modelos:
        previsto, f1_folds = validar(df, VARIAVEIS, modelos[nome])
        resultados.append(metricas(nome, y, previsto, f1_folds, "1_algoritmos"))

    # 3) ablacao: quanto cada grupo de variaveis acrescenta
    print("== Ablacao ==")
    conjuntos = {
        "A_contexto": CONTEXTO,
        "B_localizacao_contexto": LOCALIZACAO + CONTEXTO,
        "C_clima_contexto_sem_localizacao": CLIMA + CONTEXTO,
        "D_localizacao_contexto_clima": LOCALIZACAO + CONTEXTO + CLIMA,
        "E_completo_com_producao": LOCALIZACAO + CONTEXTO + CLIMA + PRODUCAO,
    }
    for nome_conjunto in conjuntos:
        previsto, f1_folds = validar(df, conjuntos[nome_conjunto], novos_modelos()["random_forest"])
        resultados.append(metricas("random_forest | " + nome_conjunto, y, previsto, f1_folds, "2_ablacao"))

    # 4) janela de 120 x 140 dias
    print("== Janela 120 x 140 dias ==")
    sem_120 = []
    for v in VARIAVEIS:
        if not v.endswith("_120d"):
            sem_120.append(v)
    janelas = {
        "janela_120d": VARIAVEIS,
        "janela_140d": sem_120 + CLIMA_140,
    }
    for nome_janela in janelas:
        previsto, f1_folds = validar(df, janelas[nome_janela], novos_modelos()["random_forest"])
        resultados.append(metricas("random_forest | " + nome_janela, y, previsto, f1_folds, "3_janela"))

    resultados = pd.DataFrame(resultados)
    print()
    print(resultados[["experimento", "modelo", "acuracia", "f1_macro", "f1_macro_desvio_folds",
                      "f1_macro_janela", "f1_macro_grupo", "f1_ciclo_21"]].to_string(index=False))

    resultados.to_csv(os.path.join(PASTA_RESULTADOS, "comparacao_modelos.csv"), index=False, sep=";", decimal=",")
    resultados["dt_processamento"] = pd.Timestamp.now()
    resultados.to_sql("comparacao_modelos", engine, schema="gold", if_exists="replace", index=False)

    return resultados


if __name__ == "__main__":
    comparar()

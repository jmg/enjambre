"""A qué PC va cada tarea. Son cuentas puras, sin red ni base: se prueban solas."""

PACIENCIA = 600  # s que espera una tarea grande antes de que le guarden una PC


def capacidad(pc, medida, reservas):
    """Lo que esta PC puede dar ahora. `reservas`: tareas de enjambre que ya tiene."""
    tope = min(pc.max_cpus or medida["cpus"], medida["cpus"])
    cpus = max(1, tope - pc.dejar_cpus)
    reservadas = sum(r["cpus"] for r in reservas)
    # Lo reservado que la tarea todavía no llegó a usar no figura en "disponible".
    pendiente = sum(max(0, r["memoria"] - r.get("usada", 0)) for r in reservas)
    return {
        "cpus": cpus, "reservadas": reservadas,
        "libres": min(cpus - reservadas, medida["cpus"] * (1 - medida["uso"])),
        "memoria_total": max(0, medida["memoria"] - pc.dejar_memoria),
        "memoria": medida["disponible"] - pc.dejar_memoria - pendiente,
        "gpus": medida["gpus"], "placa_muda": medida.get("placa_muda"), "gpus_usadas": sum(1 for r in reservas if r.get("gpu"))}


def imposible(tarea, cap):
    """Por qué esta PC no podría nunca con la tarea, ni estando vacía. None si puede."""
    if tarea["memoria"] > cap["memoria_total"]:
        return "tiene %d MB para dar y pide %d" % (cap["memoria_total"], tarea["memoria"])
    if tarea.get("gpu"):
        if cap["placa_muda"]:
            return None         # nvidia-smi no llegó a contestar: hay que volver a preguntar
        if not cap["gpus"]:
            return "no tiene GPU"
        if max(g["memoria"] for g in cap["gpus"]) < tarea.get("gpu_memoria", 0):
            return "su GPU no llega a %d MB" % tarea["gpu_memoria"]
    return None


def cabe(tarea, cap):
    pedido = min(tarea["cpus"], cap["cpus"])
    if imposible(tarea, cap) or cap["reservadas"] + pedido > cap["cpus"]:
        return False
    if tarea["memoria"] > cap["memoria"]:
        return False
    if tarea.get("gpu"):
        if cap["gpus_usadas"] >= len(cap["gpus"]):
            return False
        if max(g["libre"] for g in cap["gpus"]) < tarea.get("gpu_memoria", 0):
            return False
    return True


def sin_datos(tarea, pc):
    """Por qué la tarea no puede usar la carpeta compartida desde esa PC. None si puede o no la pidió."""
    if not tarea.get("datos") or pc.datos_id:
        return None
    if tarea["datos"] == "escribir":
        return "no tiene el disco"
    if pc.datos:
        return None
    return "no la tiene montada (enjambre datos)" if pc.local else "no ve la carpeta compartida"


def permitidas(tarea, pcs):
    return [p for p in pcs if (not tarea.get("en") or p.nombre == tarea["en"])
            and p.nombre not in tarea.get("excluir", ()) and not sin_datos(tarea, p)]


def hermana(tarea, reservas):
    """¿Ya hay ahí otra que no puede correr a la vez? También la de otro «enjambre tests» del mismo proyecto."""
    return tarea.get("una_por_pc") and any(r.get("grupo") == tarea["grupo"] or (
        r.get("una_por_pc") and r["raiz"] == tarea["raiz"]) for r in reservas)


def guardable(tarea, pc, medida, reservas):
    """¿Entraría cuando terminen las de enjambre? Si lo que falta lo ocupa otro programa o una
    hermana, guardarle la PC no la ayuda y deja esperando a todas las demás."""
    fijas = [r for r in reservas if r.get("sin_fin")]       # un modelo de IA queda hasta que lo cierran
    # De la medida y no de `reservas`: el lugar de una que terminó recién todavía figura ocupado, y se colaría otra.
    otras = [a for a in medida.get("activos", []) if not a.get("sin_fin")]
    vacia = {**medida, "disponible": medida["disponible"] + sum(a["usada"] for a in otras)}
    if any(a["gpu"] for a in otras):            # no se sabe qué placa usa cada una: por las dudas, los modelos las más grandes
        placas = sorted(medida["gpus"], key=lambda g: g["memoria"])
        n = max(0, len(placas) - sum(bool(r.get("gpu")) for r in fijas))
        vacia["gpus"] = [{**g, "libre": g["memoria"]} for g in placas[:n]] + placas[n:]
    return not hermana(tarea, reservas) and cabe(tarea, capacidad(pc, vacia, fijas))


def elegir(tarea, pcs, medidas, reservas, bloqueadas=()):
    """La PC con más CPU libre de verdad entre las que tienen lugar. None si ninguna.
    Si usa la carpeta compartida, primero la que tiene el disco."""
    mejor, puntos = None, None
    for pc in permitidas(tarea, pcs):
        if pc.nombre not in medidas or pc.nombre in bloqueadas:
            continue
        propias = reservas.get(pc.nombre, [])
        if hermana(tarea, propias):
            continue
        cap = capacidad(pc, medidas[pc.nombre], propias)
        if cabe(tarea, cap):
            p = (bool(tarea.get("datos") and pc.datos_id), cap["libres"] + pc.preferencia, cap["memoria"])
            if puntos is None or p > puntos:
                mejor, puntos = pc.nombre, p
    return mejor


def turno(uid, espera, pcs, medidas, reservas, ahora):
    """PC para la tarea `uid`, respetando a las que están antes en la cola.

    `espera` viene ordenada. Una chica puede pasar si las de adelante no entran en
    ninguna PC, pero si una lleva PACIENCIA esperando, se le guarda la mejor.
    """
    reservas = {k: list(v) for k, v in reservas.items()}
    bloqueadas = set()
    for tarea in espera:
        destino = elegir(tarea, pcs, medidas, reservas, bloqueadas)
        if tarea["uid"] == uid:
            return destino
        if destino:
            reservas.setdefault(destino, []).append(tarea)
        elif ahora - tarea["creada"] > PACIENCIA:
            candidatas = []
            for pc in permitidas(tarea, pcs):
                if pc.nombre in medidas and pc.nombre not in bloqueadas:
                    propias = reservas.get(pc.nombre, [])
                    if guardable(tarea, pc, medidas[pc.nombre], propias):
                        candidatas.append((capacidad(pc, medidas[pc.nombre], propias)["libres"], pc.nombre))
            if candidatas:
                bloqueadas.add(max(candidatas)[1])
    return None

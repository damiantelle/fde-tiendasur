"""Genera documentos/politica_devoluciones.pdf (documento ficticio de TiendaSur).

Uso: python scripts/generar_politica_pdf.py   (requiere reportlab, solo para regenerar el PDF)
"""
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

SALIDA = Path(__file__).resolve().parent.parent / "documentos" / "politica_devoluciones.pdf"

SECCIONES = [
    ("POL-1 Plazo de devolución",
     "Se aceptan devoluciones dentro de los 30 días corridos desde la fecha de recepción del pedido. "
     "El plazo se cuenta desde que el correo registra el estado ENTREGADO y no desde la fecha de compra. "
     "Las devoluciones fuera de plazo no las resuelve el agente: se derivan al supervisor, que evalúa si "
     "corresponde alguna excepción."),
    ("POL-2 Estado del producto",
     "El producto debe estar sin uso y con su caja o etiquetas originales. El calzado puede haberse probado "
     "en interiores, pero no debe tener marcas de suela. La indumentaria no debe estar lavada ni tener las "
     "etiquetas removidas. Si el producto no cumple el estado exigido, la devolución se rechaza y el caso "
     "se deriva al supervisor."),
    ("POL-3 Cambios de talle o color",
     "El cambio de talle o color depende del stock disponible. El agente verifica el stock antes de "
     "confirmar el cambio. Si no hay stock del talle o color pedido, se ofrece al cliente una nota de crédito "
     "o la devolución del producto. Se permite un solo cambio por pedido. Si el nuevo producto cuesta más, "
     "el cliente abona la diferencia."),
    ("POL-4 Montos y aprobación",
     "Las devoluciones de más de $150.000 las aprueba un supervisor y quedan pendientes hasta su decisión. "
     "Las devoluciones de hasta $150.000 las registra el agente directamente. En todos los casos se registra "
     "quién aprobó o rechazó y en qué fecha. El agente nunca promete un reintegro: solo informa que el caso "
     "fue registrado."),
    ("POL-5 Excepciones por categoría y resoluciones internas",
     "Algunas categorías de producto tienen reglas propias, fijadas en resoluciones internas. "
     "RES_DEV_071: la ropa interior y los trajes de baño no admiten devolución, salvo falla de fabricación comprobada. "
     "RES_DEV_072: los accesorios de higiene personal no admiten devolución una vez abiertos. "
     "RES_DEV_073: los productos electrónicos admiten devolución dentro de los 15 días con su embalaje completo. "
     "RES_DEV_074: los productos personalizados no admiten devolución, salvo error de TiendaSur. "
     "RES_DEV_075: los packs se devuelven completos y no se aceptan devoluciones parciales de un pack. "
     "RES_DEV_076: los productos importados admiten devolución dentro de los 45 días. "
     "RES_DEV_077: los productos de outlet admiten devolución dentro de los 15 días y únicamente por falla de fabricación. "
     "Ante una duda sobre la categoría de un producto, el caso se deriva al supervisor."),
]


def main():
    estilos = getSampleStyleSheet()
    titulo = ParagraphStyle("t", parent=estilos["Title"], fontSize=17, spaceAfter=4)
    sub = ParagraphStyle("s", parent=estilos["Normal"], fontSize=9, textColor="#555555", spaceAfter=10)
    h = ParagraphStyle("h", parent=estilos["Heading2"], fontSize=12, spaceBefore=12, spaceAfter=4)
    cuerpo = ParagraphStyle("b", parent=estilos["BodyText"], fontSize=10.5, leading=15)
    partes = [Paragraph("Política de devoluciones y cambios - TiendaSur", titulo),
              Paragraph("Documento ficticio para el curso. Versión 3.2. Uso interno del equipo de atención.", sub)]
    for encabezado, texto in SECCIONES:
        partes += [Paragraph(encabezado, h), Paragraph(texto, cuerpo), Spacer(1, 2)]
    SALIDA.parent.mkdir(exist_ok=True)
    SimpleDocTemplate(str(SALIDA), pagesize=A4, leftMargin=22 * mm, rightMargin=22 * mm,
                      topMargin=20 * mm, bottomMargin=20 * mm,
                      title="Política de devoluciones y cambios - TiendaSur").build(partes)
    print("PDF generado:", SALIDA)


if __name__ == "__main__":
    main()

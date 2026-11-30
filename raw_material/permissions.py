BOM_VIEW = ('raw_material.view_billofmaterials',)
BOM_COMPONENT_VIEW = ('raw_material.view_bomcomponent',)
BOM_ADD = ('raw_material.add_billofmaterials', 'raw_material.add_bomcomponent')
BOM_CREATE = (*BOM_VIEW, *BOM_ADD)
BOM_EDIT = (
    *BOM_VIEW, *BOM_COMPONENT_VIEW, 'raw_material.change_billofmaterials',
    'raw_material.add_bomcomponent', 'raw_material.change_bomcomponent', 'raw_material.delete_bomcomponent',
)
BOM_DELETE = ('raw_material.delete_billofmaterials', 'raw_material.delete_bomcomponent')

PRODUCTION_VIEW = ('raw_material.view_productionorder',)
PRODUCTION_LINE_VIEW = ('raw_material.view_productionmaterialline',)
PRODUCTION_ADD = ('raw_material.add_productionorder', 'raw_material.add_productionmaterialline')
PRODUCTION_CREATE = (*PRODUCTION_VIEW, *PRODUCTION_ADD)
PRODUCTION_EDIT = (
    *PRODUCTION_VIEW, *PRODUCTION_LINE_VIEW, 'raw_material.change_productionorder',
    'raw_material.add_productionmaterialline', 'raw_material.change_productionmaterialline',
    'raw_material.delete_productionmaterialline',
)
PRODUCTION_COMPLETE = ('raw_material.change_productionorder',)
PRODUCTION_DELETE = ('raw_material.delete_productionorder', 'raw_material.delete_productionmaterialline')

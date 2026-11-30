BOM_VIEW = ('manufacturing.view_billofmaterials',)
BOM_COMPONENT_VIEW = ('manufacturing.view_bomcomponent',)
BOM_ADD = ('manufacturing.add_billofmaterials', 'manufacturing.add_bomcomponent')
BOM_CREATE = (*BOM_VIEW, *BOM_ADD)
BOM_EDIT = (
    *BOM_VIEW, *BOM_COMPONENT_VIEW, 'manufacturing.change_billofmaterials',
    'manufacturing.add_bomcomponent', 'manufacturing.change_bomcomponent', 'manufacturing.delete_bomcomponent',
)
BOM_DELETE = ('manufacturing.delete_billofmaterials', 'manufacturing.delete_bomcomponent')

PRODUCTION_VIEW = ('manufacturing.view_productionorder',)
PRODUCTION_LINE_VIEW = ('manufacturing.view_productionmaterialline',)
PRODUCTION_ADD = ('manufacturing.add_productionorder', 'manufacturing.add_productionmaterialline')
PRODUCTION_CREATE = (*PRODUCTION_VIEW, *PRODUCTION_ADD)
PRODUCTION_EDIT = (
    *PRODUCTION_VIEW, *PRODUCTION_LINE_VIEW, 'manufacturing.change_productionorder',
    'manufacturing.add_productionmaterialline', 'manufacturing.change_productionmaterialline',
    'manufacturing.delete_productionmaterialline',
)
PRODUCTION_COMPLETE = ('manufacturing.change_productionorder',)
PRODUCTION_DELETE = ('manufacturing.delete_productionorder', 'manufacturing.delete_productionmaterialline')

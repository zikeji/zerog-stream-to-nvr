s/Manufacturer: 'Onvif'/Manufacturer: 'Comma'/
s/Model: 'Cardinal'/Model: this.config.name.replace('Comma', '')/
s#hardware/Onvif#hardware/Comma#
s#name/Cardinal#name/${this.config.name}#
s#forceSoap12Headers: true#&, wsdl_options: {overrideImportLocation: url => url.replace(/^https?:\\/\\//, '/onvif/schemas/')}#
s#startServer() {#& require('./audio')(this); require('./snapshot')(this);#

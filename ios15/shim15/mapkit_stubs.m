// MapKit classes added in iOS 16 that EncoreApps16.dylib references as ObjC class symbols.
//
// On iOS 15.4.1 these classes do not exist in MapKit. Here they are real ObjC classes exported by this dylib (so dyld's
// class bindings succeed and NSClassFromString can find them). Instances are plain stand-ins: selectors they do not
// implement are answered through NSInvocation with zeroed return storage instead of aborting with "unrecognized
// selector". No category is installed on NSObject, so nothing global is affected.
#import <Foundation/Foundation.h>
#import <UIKit/UIKit.h>

static NSMethodSignature *ShimSignatureForSelector(SEL sel) {
    NSMethodSignature *own = [NSObject instanceMethodSignatureForSelector:sel];
    return own ?: [NSMethodSignature signatureWithObjCTypes:"@@:"];
}

static void ShimForwardInvocation(NSInvocation *invocation) {
    NSUInteger size = invocation.methodSignature.methodReturnLength;
    if (size > 0) {
        void *storage = calloc(size, 1);
        if (storage) {
            [invocation setReturnValue:storage];
            free(storage);
        }
    }
}

@interface Encore15MapStubObject : NSObject
@end

@implementation Encore15MapStubObject
- (NSMethodSignature *)methodSignatureForSelector:(SEL)sel {
    return ShimSignatureForSelector(sel);
}
- (void)forwardInvocation:(NSInvocation *)invocation {
    ShimForwardInvocation(invocation);
}
+ (NSMethodSignature *)methodSignatureForSelector:(SEL)sel {
    return [NSMethodSignature signatureWithObjCTypes:"@@:"];
}
+ (void)forwardInvocation:(NSInvocation *)invocation {
    ShimForwardInvocation(invocation);
}
@end

@interface MKStandardMapConfiguration : Encore15MapStubObject
@end
@implementation MKStandardMapConfiguration
@end

@interface MKHybridMapConfiguration : Encore15MapStubObject
@end
@implementation MKHybridMapConfiguration
@end

@interface MKImageryMapConfiguration : Encore15MapStubObject
@end
@implementation MKImageryMapConfiguration
@end

@interface MKLookAroundViewController : UIViewController
@end
@implementation MKLookAroundViewController
- (NSMethodSignature *)methodSignatureForSelector:(SEL)sel {
    NSMethodSignature *own = [super methodSignatureForSelector:sel];
    return own ?: ShimSignatureForSelector(sel);
}
- (void)forwardInvocation:(NSInvocation *)invocation {
    ShimForwardInvocation(invocation);
}
+ (NSMethodSignature *)methodSignatureForSelector:(SEL)sel {
    return [NSMethodSignature signatureWithObjCTypes:"@@:"];
}
+ (void)forwardInvocation:(NSInvocation *)invocation {
    ShimForwardInvocation(invocation);
}
@end
